# Reminder queue (bulk "Enviar lembrete") regression tests: enqueue, dedupe, worker processing, restart survival, auth
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone

import pytest
import requests
from dotenv import dotenv_values
from pymongo import MongoClient

BASE_URL = dotenv_values('/app/frontend/.env')['REACT_APP_BACKEND_URL'].rstrip('/')
_env = dotenv_values('/app/backend/.env')
db = MongoClient(_env['MONGO_URL'])[_env['DB_NAME']]
GAP = int(_env.get('EMAIL_SEND_GAP_SEC') or 70)

SEEDED_IDS = []


def _seed(nome, email, pix_status='Aguardando pagamento', finalized=True):
    iid = str(uuid.uuid4())
    doc = {'id': iid, 'cpf': f"{uuid.uuid4().int % 10**11:011d}", 'nome': f'TEST_{nome}',
           'finalized': finalized, 'pix_status': pix_status, 'created_at': datetime.now(timezone.utc),
           'protocolo': f'TEST{uuid.uuid4().hex[:8].upper()}'}
    if email is not None:
        doc['email'] = email
    db.inscricoes.insert_one(doc)
    SEEDED_IDS.append(iid)
    return iid


def _wait_done(ids, timeout):
    end = time.time() + timeout
    while time.time() < end:
        left = db.reminder_queue.count_documents({'inscricao_id': {'$in': ids}, 'status': {'$in': ['pending', 'processing']}})
        if left == 0:
            return True
        time.sleep(3)
    return False


@pytest.fixture(scope='module')
def token():
    r = requests.post(f'{BASE_URL}/api/admin/auth/login', json={'username': 'donas', 'password': 'Seinao10@@'})
    assert r.status_code == 200, r.text
    return r.json()['token']


@pytest.fixture(scope='module')
def H(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture(scope='module', autouse=True)
def cleanup():
    yield
    db.reminder_queue.delete_many({'inscricao_id': {'$in': SEEDED_IDS}})
    db.reminder_logs.delete_many({'inscricao_id': {'$in': SEEDED_IDS}})
    db.inscricoes.delete_many({'id': {'$in': SEEDED_IDS}})


STATE = {}


class TestReminderQueue:
    def test_auth_required(self):
        assert requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders').status_code in (401, 403)
        assert requests.get(f'{BASE_URL}/api/admin/inscriptions/reminder-queue').status_code in (401, 403)

    def test_enqueue_all_eligible(self, H):
        elig = [_seed(f'P{i}', 'delivered@resend.dev' if i == 0 else f'delivered+{i}@resend.dev') for i in range(4)]
        _seed('PAGO', 'delivered+paid@resend.dev', pix_status='Pago')
        _seed('BADMAIL', 'not-an-email')
        _seed('NOMAIL', None)
        STATE['elig'] = elig
        r = requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders', headers=H)
        assert r.status_code == 200, r.text
        j = r.json()
        print(j)
        assert j['queued'] == 4
        assert j['skipped_paid'] == 1
        assert j['skipped_no_email'] == 2
        assert j['total'] == 7
        assert db.reminder_queue.count_documents({'inscricao_id': {'$in': elig}}) == 4

    def test_no_duplicates(self, H):
        r = requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders', headers=H)
        j = r.json()
        print(j)
        assert j['queued'] == 0
        assert j['skipped_already_queued'] + j['skipped_recent'] == 4
        assert db.reminder_queue.count_documents({'inscricao_id': {'$in': STATE['elig']}}) == 4

    def test_queue_status_endpoint(self, H):
        r = requests.get(f'{BASE_URL}/api/admin/inscriptions/reminder-queue', headers=H)
        assert r.status_code == 200
        j = r.json()
        print(j)
        assert set(j) == {'pending', 'processing', 'sent', 'failed', 'skipped'}
        assert all(isinstance(v, int) for v in j.values())

    def test_all_processed_sequentially(self, H):
        elig = STATE['elig']
        assert _wait_done(elig, timeout=4 * (GAP + 10) + 30), 'queue did not drain'
        items = list(db.reminder_queue.find({'inscricao_id': {'$in': elig}}, {'_id': 0}))
        statuses = [i['status'] for i in items]
        print('statuses', statuses)
        starts = sorted(i['started_at'] for i in items if i.get('started_at'))
        gaps = [(b - a).total_seconds() for a, b in zip(starts, starts[1:])]
        print('gaps between sends', gaps)
        assert all(g >= GAP - 0.5 for g in gaps)
        assert all(s in ('sent', 'failed') for s in statuses)
        for iid in elig:
            st = next(i['status'] for i in items if i['inscricao_id'] == iid)
            logs = db.reminder_logs.count_documents({'inscricao_id': iid})
            assert logs >= 1
            if st == 'sent':
                d = db.inscricoes.find_one({'id': iid})
                assert d.get('last_reminder_at') and d.get('reminders_count') == 1
        assert statuses.count('sent') == 4, f'not all sent: {statuses}'

    def test_cooldown_after_send(self, H):
        j = requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders', headers=H).json()
        print(j)
        assert j['queued'] == 0 and j['skipped_recent'] == 4

    def test_survives_restart(self, H):
        batch = [_seed(f'R{i}', f'delivered+r{i}@resend.dev') for i in range(4)]
        j = requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders', headers=H).json()
        print(j)
        assert j['queued'] == 4
        time.sleep(GAP + 2)
        pending_before = db.reminder_queue.count_documents({'inscricao_id': {'$in': batch}, 'status': {'$in': ['pending', 'processing']}})
        print('pending before restart', pending_before)
        assert pending_before >= 1
        subprocess.run(['sudo', 'supervisorctl', 'restart', 'backend'], check=True, capture_output=True)
        for _ in range(30):
            try:
                if requests.get(f'{BASE_URL}/api/admin/inscriptions/reminder-queue', headers=H, timeout=5).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(2)
        assert _wait_done(batch, timeout=4 * (GAP + 10) + 60), 'queue did not drain after restart'
        statuses = [i['status'] for i in db.reminder_queue.find({'inscricao_id': {'$in': batch}})]
        print('after restart statuses', statuses)
        assert statuses.count('sent') == 4
        assert db.reminder_queue.count_documents({'inscricao_id': {'$in': batch}}) == 4


class TestFailureIsolation:
    # A failing item (email guard ValueError via 'cvv' in name) must not stop the next items
    def test_failure_does_not_stop_queue(self, H):
        time.sleep(1)
        a = _seed('F_ok1', 'delivered+f1@resend.dev')
        time.sleep(0.05)
        b = _seed('cvv', 'delivered+f2@resend.dev')
        time.sleep(0.05)
        c = _seed('F_ok3', 'delivered+f3@resend.dev')
        j = requests.post(f'{BASE_URL}/api/admin/inscriptions/send-reminders', headers=H).json()
        assert j['queued'] == 3
        assert _wait_done([a, b, c], timeout=3 * (GAP + 10) + 30)
        st = {i['inscricao_id']: i['status'] for i in db.reminder_queue.find({'inscricao_id': {'$in': [a, b, c]}})}
        print(st)
        assert st[a] == 'sent' and st[b] == 'failed' and st[c] == 'sent'
        assert db.reminder_logs.find_one({'inscricao_id': b})['status'] == 'failed'

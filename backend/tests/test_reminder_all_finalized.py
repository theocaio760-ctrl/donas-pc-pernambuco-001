# Bulk "Enviar lembrete": enqueue ALL finalized inscriptions (paid/unpaid/recently reminded), skip only invalid email, dedupe, paid processed
import time
import uuid
from datetime import datetime, timezone, timedelta

import pytest
import requests
from dotenv import dotenv_values
from pymongo import MongoClient

BASE_URL = dotenv_values('/app/frontend/.env')['REACT_APP_BACKEND_URL'].rstrip('/')
_env = dotenv_values('/app/backend/.env')
db = MongoClient(_env['MONGO_URL'])[_env['DB_NAME']]
URL = f'{BASE_URL}/api/admin/inscriptions/send-reminders'

SEEDED = []
S = {}


def _seed(tag, email, pix_status='Aguardando pagamento', offset=0, **extra):
    iid = str(uuid.uuid4())
    doc = {'id': iid, 'cpf': f"{uuid.uuid4().int % 10**11:011d}", 'nome': f'TEST_{tag}', 'finalized': True,
           'pix_status': pix_status, 'created_at': datetime.now(timezone.utc) - timedelta(days=3650) + timedelta(seconds=offset),
           'protocolo': f'TEST{uuid.uuid4().hex[:8].upper()}', **extra}
    if email is not None:
        doc['email'] = email
    db.inscricoes.insert_one(doc)
    SEEDED.append(iid)
    return iid


@pytest.fixture(scope='module')
def H():
    r = requests.post(f'{BASE_URL}/api/admin/auth/login', json={'username': 'donas', 'password': 'Seinao10@@'})
    assert r.status_code == 200, r.text
    return {'Authorization': f"Bearer {r.json()['token']}"}


@pytest.fixture(scope='module', autouse=True)
def cleanup():
    yield
    db.reminder_queue.delete_many({'inscricao_id': {'$in': SEEDED}})
    db.reminder_logs.delete_many({'inscricao_id': {'$in': SEEDED}})
    db.events.delete_many({'data.email': {'$regex': r'^delivered\+ta'}})
    db.inscricoes.delete_many({'id': {'$in': SEEDED}})


class TestSendRemindersAll:
    def test_auth_required(self):
        assert requests.post(URL).status_code in (401, 403)
        assert requests.post(URL, headers={'Authorization': 'Bearer bad'}).status_code in (401, 403)

    def test_enqueue_everyone_finalized(self, H):
        S['paid'] = _seed('PAGO', 'delivered+tapaid@resend.dev', pix_status='Pago', offset=0)
        S['u1'] = _seed('U1', 'delivered+tau1@resend.dev', offset=1)
        S['u2'] = _seed('U2', 'delivered+tau2@resend.dev', offset=2)
        S['recent'] = _seed('RECENT', 'delivered+tarecent@resend.dev', offset=3,
                            last_reminder_at=datetime.now(timezone.utc), reminders_count=1)
        S['bad'] = _seed('BAD', 'not-an-email', offset=4)
        S['none'] = _seed('NONE', None, offset=5)
        r = requests.post(URL, headers=H)
        assert r.status_code == 200, r.text
        j = r.json()
        print(j)
        assert set(j) == {'ok', 'total', 'queued', 'skipped_no_email', 'skipped_already_queued'}
        assert j['queued'] == 4 and j['skipped_no_email'] == 2 and j['skipped_already_queued'] == 0
        assert j['total'] == 6
        q = list(db.reminder_queue.find({'inscricao_id': {'$in': SEEDED}}, {'_id': 0}))
        assert {x['inscricao_id'] for x in q} == {S['paid'], S['u1'], S['u2'], S['recent']}
        assert all(x['status'] in ('pending', 'processing') for x in q)

    def test_second_post_no_duplicates(self, H):
        j = requests.post(URL, headers=H).json()
        print(j)
        assert j['queued'] == 0 and j['skipped_already_queued'] == 4 and j['skipped_no_email'] == 2
        assert db.reminder_queue.count_documents({'inscricao_id': {'$in': SEEDED}}) == 4

    def test_paid_processed_not_skipped(self):
        # paid is oldest -> picked first by worker (polls every 5s); then remove the rest so no more emails go out
        end = time.time() + 40
        item = None
        while time.time() < end:
            item = db.reminder_queue.find_one({'inscricao_id': S['paid']}, {'_id': 0})
            if item['status'] not in ('pending', 'processing'):
                break
            time.sleep(1)
        db.reminder_queue.delete_many({'inscricao_id': {'$in': SEEDED}, 'status': 'pending'})
        print('paid item', item)
        assert item['status'] in ('sent', 'failed'), item
        assert item['status'] != 'skipped'
        log = db.reminder_logs.find_one({'inscricao_id': S['paid']})
        print('log', log)
        assert log is not None

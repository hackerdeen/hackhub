from time import time

from flask import request, Response
from hackhub import app, write_transaction
from member import is_active_member
from unlock import unlock


@app.route('/api/sms', methods=['POST'])
def recv_sms():
    message = request.form['Body'].upper()
    with write_transaction() as db:
        for row in db.execute("SELECT code, user FROM door_codes WHERE used IS NULL"):
            if row['code'] in message:
                if not is_active_member(db, row['user']):
                    return Response("The owner of that code is not an active member.",
                                    content_type='text/plain')
                _, response = unlock(row['user'])
                db.execute("UPDATE door_codes SET used=? WHERE code=? AND used IS NULL",
                           (int(time()), row['code']))
                return Response(response, content_type='text/plain')
    return Response("Unknown code.", content_type='text/plain')

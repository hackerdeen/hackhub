from flask import jsonify, redirect, abort
import hackhub
from hackhub import app
from status import Status, StatusTable, new_status

@app.route("/api/statuses", methods=['GET'])
def webapi_statuses_home():
    return redirect('/api/statuses/0')

@app.route('/api/statuses/<start>', methods=['GET'])
def webapi_statuses_block(start):
    return jsonify({'result': [tuple(row) for row in StatusTable(start).status]})

@app.route("/api/status")
def webapi_status_home():
    return redirect('/api/status/current')

@app.route("/api/status/<theid>", methods=['GET'])
def webapi_status(theid):
    if theid == "current":
        theid = -1
    try:
        status = Status(theid).status
    except LookupError:
        abort(404)
    return jsonify({'result': status})

@app.route("/api/status/<secret>/<action>")
def change_status(secret, action):
    who = hackhub.status_api_secrets.get(secret.lower())
    states = {'open': 1, 'close': 0, 'toggle': 'toggle'}
    action = action.lower()
    if who is None or action not in states:
        abort(404)
    state, message = new_status(states[action], None, who)
    if message is None:
        return jsonify({'msg': 'Already open' if state else 'Already closed'})
    return jsonify({'msg': ('Opened: ' if state else 'Closed: ') + message})

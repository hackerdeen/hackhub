from flask import jsonify, redirect, abort
import hackhub
from hackhub import app
from status import Status, StatusTable
import random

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

def close_space(who):
    msg = random.choice(hackhub.close_msgs)
    hackhub.new_status(0, msg, who)
    return jsonify({"msg": "Closed: "+msg})

def open_space(who):
    msg = random.choice(hackhub.open_msgs)
    hackhub.new_status(1, msg, who)
    return jsonify({"msg": "Opened: "+msg})

@app.route("/api/status/<secret>/<action>")
def change_status(secret, action):
    secret = secret.lower()
    if not secret in hackhub.status_api_secrets:
        abort(404)
    who = hackhub.status_api_secrets[secret]
    current = hackhub.Status()
    action = action.lower()
    if action == "open":
        if current.status["open"]:
            return jsonify({"msg": "Already open"})
        else:
            return open_space(who)
    elif action == "close":
        if current.status["open"]:
            return close_space(who)
        else:
            return jsonify({"msg": "Already closed"})
    elif action =="toggle":
        if current.status["open"]:
            return close_space(who)
        else:
            return open_space(who)
    else:
        return abort(404)

from base64 import b64encode
from io import BytesIO

from flask import jsonify
from hackhub import app
import settings
#

@app.route("/api/membership", methods=['GET'])
def api_membership():
    from payments import membership
    return jsonify({'columns':('month','year','num_members'),
                    'membership':membership()})

@app.route("/api/membership/graph", methods=['GET'])
def api_membership_graph():
    from payments import membership
    from matplotlib import pyplot as plt

    page='''
<html>
<body>
<img src="data:image/png;base64,{}"/>
</body>
</html>
'''
    members = list(reversed(membership()))
    counts = [count for month, year, count in members]
    dates = [f"{year % 100:02}/{month}" for month, year, count in members]
    positions = range(len(dates))
    with plt.xkcd():
        fig, ax = plt.subplots()
        try:
            ax.bar(positions, counts, width=1)
            ax.set_xticks(positions, dates, rotation=90)
            ax.set_xlabel('Date')
            ax.set_ylabel('Members')
            fig.subplots_adjust(bottom=0.15)
            with BytesIO() as image:
                fig.savefig(image, format='png', backend='agg')
                data = b64encode(image.getvalue()).decode('ascii')
        finally:
            plt.close(fig)

    return page.format(data)
     
def members_list():
    from payments import member_list
    page = ''
    for email, name in list(member_list().items()):
        line = name + " " + email + "\n"
        page += line
    return page

if settings.EMAIL_LIST_PATH:
    app.add_url_rule(settings.EMAIL_LIST_PATH, view_func=members_list, methods=['GET'])

# Settings
SQLITE_DB = "/home/hackhub/hackhub.db"


DOOR_CODE = None
status_api_secrets = {}  # Deprecated shared-secret HTTP status API.
SPACE_STATUS_MQTT_ENABLED = False
SPACE_STATUS_MQTT_HOST = ""
SPACE_STATUS_MQTT_PORT = 8883
SPACE_STATUS_MQTT_USERNAME = ""
SPACE_STATUS_MQTT_PASSWORD = ""
SPACE_STATUS_MQTT_CA_FILE = None  # Use system trust when unset.
SPACE_STATUS_MQTT_CLIENT_ID = "hackhub-space-status"
SPACE_STATUS_MQTT_ACTOR = "mqtt-space-status"
SPACE_STATUS_MQTT_SET_TOPIC = "57north/space/status/set"
SPACE_STATUS_MQTT_STATE_TOPIC = "57north/space/status/state"
SPACE_STATUS_MQTT_AVAILABILITY_TOPIC = "57north/space/status/availability"
MESSAGES_FILE = "msgs.txt"
KEYCLOAK_OIDC_CLIENT_UUID = ""
KEYCLOAK_MEMBERS_GROUP_UUID = ""
KEYCLOAK_REMOTE_GROUP_UUID = ""
KEYCLOAK_DIRECTORS_GROUP_UUID = ""
KEYCLOAK_TREASURER_GROUP_UUID = ""
MONTHLY_SUBSCRIPTION_RATES = {"standard": "20.00", "remote": "2.50"}
MEMBERSHIP_ARTICLES_URL = "https://57north.org.uk/about"

# Deployment settings can override these defaults.
from local_settings import *

# This is used as the basis for the SpaceAPI
spaceapi = {
  "api":"0.13",
  "space":"57North Hacklab",
  "url":"https://57north.org.uk/",
  "state":{
    "icon":{
      "open": "https://57north.org.uk/57_North_CLL_open.png",
      "closed": "https://57north.org.uk/57_North_CLL_closed.png"
    }
  },
  "location":{
    "address":"57North Hacklab, c/o Aberdeen Action on Disability, Suite H, Kettock Lodge, Innovation Park, Campus Two, Bridge of Don, Aberdeen AB22 8GU",
    "lat":57.179470,
    "lon":-2.110614
  },
  "contact":{
    "twitter":"@57NorthHacklab",
    "ml":"57north-discuss@lists.57north.org.uk",
    "irc":"irc://irc.libera.chat/#57N",
    "issue_mail":"contact@57north.org.uk",
    "phone":"+443304450576",
    "phone_gb_local":"+441224900457",
    "phone_de":"+49221569191057",
    "sip":"sip:1057@hg.eventphone.de"
  },
  "issue_report_channels":[
    "issue_mail"
  ],
  "feeds":{
    "calendar":{
      "type":"ical",
      "url":"http://opentechcalendar.co.uk/api1/group/151/events.ical"
    }
  },
  "logo":"https://57north.org.uk/wiki_logo.png"
}

common_msgs = ["alrighty then", "Ummm...","Welcome to the internet of things.", "I can haz hax?",
               "I need to put something here", "Hacky hack hack",
               "I don't want to interrupt, but did you hear about my weapons-grade plutonium?"]

open_msgs = common_msgs + ["Commence hacking",  "Man your hackstations", "Hackurday", "Happy New Hack",
                           "TODO: open message", "Open? Open!", 
                           "WARN: closed has been deprecated.", "let the blinkenlights blink",
                           "Space is very open. Now so is the space.", "Openness detected",
                           "Frankly, we're very open.", "So open"]
             
close_msgs = common_msgs + ["Cease hacking", "Stand down from hackstations", "Ex-hack",
                            "exit pursued by bear", "TODO: close message", "Closed? Closed.",
                            "A state of closedness has been detected.", "Dim the blinkenlights",
                            "Done."]

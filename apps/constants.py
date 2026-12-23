from enum import IntEnum, StrEnum


class HandleUpdateStatusResponseCode(IntEnum):
    NO_ACTION = 0
    UPDATED_STATUS = 1
    UPDATED_TIME_OF_STATUS = 2
    CREATED_FIRST_STATUS = 3
    OBJECT_NOT_FOUND = 4
    DEFERRED_TO_AGGREGATION = 5


class AppActionOrigin(StrEnum):
    UNSET = "UNSET"
    USER = "USER"
    SYSTEM = "SYSTEM"


DRAFT_VISIBILITY_INFO_KEY = "draft_visibility"
APP_METADATA_EXCLUDED_FIELDS = (
    "_state",
    "environment_variables",
    "environment_secret_imports",
    "k8s_values",
    "k8s_values_override",
)

# App analytics card on the app details page: the number of days it covers, ending yesterday,
# and how many countries and page paths its top lists show
APP_STATS_PERIOD_DAYS = 30
APP_STATS_TOP_COUNT = 5
APP_STATS_STORED_PATHS_COUNT = 100


HELP_MESSAGE_MAP = {
    "name": "The app title is visible in the app catalogue if the app is public",
    "description": "The app description is visible in the app catalogue if the app is public.",
    "tags": "These keywords are displayed along with the description in the app catalogue if the app is public.",
    "invenio_tags": "Add subjects and keywords describing your app from controlled vocabularies "
    "(MeSH, EuroSciVoc, GEMET). These will enhance discoverability of your app.",
    "subdomain": "Valid subdomain names have minimum length of 3 characters and may contain lower case letters a-z "
    "and numbers 0-9 and a hyphen '-'. The hyphen should not be at the start or end of the subdomain.",
    "access": "Public apps will be included in the public app catalogue and can be accessed by anyone that has "
    "the link to them. Link apps are only accessible to those who have a direct link, they are not "
    "listed in the public catalogue. "
    "Project apps can only be accessed by project members. Private apps are only accessible by the user that "
    "created the app. Draft option will only save the content of the form, not launch your application. ",
    "source_code_url": "This URL is listed in the app catalogue if your app is public.",
    "flavor": "Hardware allocation for your app. Only one option is available by default. If your app requires more "
    "hardware resources, get in touch with us (serve@scilifelab.se) with a request.",
    "image": "This information is used to host the application on our servers. Docker Image for the app uploaded "
    "to DockerHub or GitHub. Each version of your app should have a unique "
    "tag.",
    "path": "Specify the path inside the container that you want to be persistent (path to database or similar). If "
    "you follow our guide to build the container, then please include the username in the path as well.",
    "port": "This information is used to host the application on our servers.",
    "note_on_linkonly_privacy": "This will not be published anywhere. We use this information internally to keep "
    "track of apps available through SciLifeLab Serve.",
    "environment": "Select the environment that you want to use for your app. The environment is a Docker image that "
    "contains the software and dependencies needed to run your app.",
    "environment_variables": "Environment settings set here are available to the application. "
    "Configuration values also appear in public DOI records and Run Locally instructions. "
    "To add a secret reference, get in touch with the team (serve@scilifelab.se). "
    "Please keep in mind that we discourage use of environmental variables unless it is absolutely necessary "
    "for your application",
    "mount_path": "Specify the path inside your Docker container that you want to persist; for example, the directory "
    "where you plan to store or load data. If you followed our guide to build the Docker container, "
    "please include the username you specified in the Dockerfile as part of the path.",
    "volume": "This is where this application will be able to read, edit, and save files.",
}

UNIVERSITY_NAMES = {
    "bth": "Blekinge Tekniska Högskola (Blekinge Institute of Technology)",
    "chalmers": "Chalmers tekniska högskola (Chalmers University of Technology)",
    "du": "Högskolan Dalarna (Dalarna University)",
    "fhs": "Försvarshögskolan (Swedish Defence University)",
    "gih": "Gymnastik- och idrottshögskolan (Swedish School of Sport and Health Sciences)",
    "gu": "Göteborgs universitet (University of Gothenburg)",
    "hb": "Högskolan i Borås (University of Borås)",
    "hh": "Högskolan i Halmstad (Halmstad University)",
    "hhs": "Handelshögskolan i Stockholm (Stockholm School of Economics)",
    "hig": "Högskolan i Gävle (University of Gävle)",
    "his": "Högskolan i Skövde (University of Skövde)",
    "hkr": "Högskolan Kristianstad (Kristianstad University)",
    "hv": "Högskolan Väst (University West)",
    "ju": "Högskolan i Jönköping (Jönköping University)",
    "kau": "Karlstads universitet (Karlstad University)",
    "ki": "Karolinska Institutet (Karolinska Institute)",
    "kth": "Kungliga Tekniska Högskolan (Royal Institute of Technology)",
    "liu": "Linköpings universitet (Linköping University)",
    "lnu": "Linnéuniversitetet (Linnaeus University)",
    "ltu": "Luleå tekniska universitet (Luleå University of Technology)",
    "lu": "Lunds universitet (Lund University)",
    "lth": "Lunds tekniska högskola (Faculty of Engineering, Lund University)",
    "mau": "Malmö universitet (Malmö University)",
    "mdu": "Mälardalens universitet (Mälardalen University)",
    "miun": "Mittuniversitetet (Mid Sweden University)",
    "nrm": "The Swedish Museum of Natural History",
    "oru": "Örebro universitet (Örebro University)",
    "sh": "Södertörns högskola (Södertörn University)",
    "slu": "Sveriges lantbruksuniversitet (Swedish University of Agricultural Sciences)",
    "su": "Stockholms universitet (Stockholm University)",
    "umu": "Umeå universitet (Umeå University)",
    "uu": "Uppsala universitet (Uppsala University)",
}

INVENIO_RECORD_REMOVAL_REASON_LABELS = {
    "duplicate": "Duplicate of another record",
    "retracted": "Retraction/Withdrawal of a record",
    "replaced": "Substitution",
    "spam": "Spam",
    "copyright": "Copyright infringement",
    "personal-data": "Personal data issue",
    "take-down-request": "Take-down request",
    "disputed-authorship": "Disputed authorship",
    "misconduct": "Misconduct",
    "fraud": "Fraud",
    "out-of-scope": "Content out of scope for repository",
}

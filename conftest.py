"""Never use a running paper account from tests, including during collection."""
import os
import tempfile

_temp=tempfile.TemporaryDirectory()
os.environ["BOT_DATA_DIR"]=_temp.name
os.environ["BOT_FEED"]="demo"

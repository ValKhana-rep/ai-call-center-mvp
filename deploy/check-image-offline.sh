#!/usr/bin/env bash
set -euo pipefail

# Offline proof for a built ACC Frappe image. deploy/build-image.sh calls it after the smoke test; it is
# not copied into the image. Every docker run uses --network none, so nothing can be downloaded.
#
#   bash deploy/check-image-offline.sh <image-tag>
#
#   1. `ps` exists. frappe/flow/daemon/lifecycle.py _is_daemon runs `ps -p <pid> -o args=` (P-121).
#   2. The NLTK names that helpdesk.search.download_corpus checks (P-104, P-131) resolve under
#      /usr/share/nltk_data with no network. Only the POS tagger is the real package. The punkt_tab and
#      brown zips are placeholders the build writes, so the real data must be absent. Then TextBlob
#      gives nouns for "reset my password", and its noun_phrases raise MissingCorpusError.
#      Each check fails with one message.

IMAGE="${1:?usage: check-image-offline.sh <image-tag>}"
PYTHON=/home/frappe/frappe-bench/env/bin/python

ps_out="$(docker run --rm --network none --entrypoint ps "${IMAGE}" -p 1 -o args=)" \
  || { echo "Error: ps is missing from the image" >&2; exit 1; }
[[ -n "${ps_out}" ]] || { echo "Error: ps printed nothing" >&2; exit 1; }
echo "ps -p 1 -o args= -> ${ps_out}"

offline_check='
import os
import sys
import zipfile

from nltk import data
from textblob import TextBlob
from textblob.exceptions import MissingCorpusError

ROOT = "/usr/share/nltk_data"
# helpdesk/search.py download_corpus (pinned commit) checks exactly these three zips.
ZIPS = ["taggers/averaged_perceptron_tagger_eng.zip", "tokenizers/punkt_tab.zip", "corpora/brown.zip"]
PUNKT_EMPTY = ["collocations.tab", "sent_starters.txt", "abbrev_types.txt", "ortho_context.tab"]
PLACEHOLDER = "Placeholder written by the ACC image build."

# (a) The three names resolve under ROOT. download_corpus would download any that does not.
for res in ZIPS:
    try:
        found = str(data.find(res))
    except Exception:  # LookupError when missing; nltk opens the zip, so a corrupt zip lands here too
        sys.exit(f"Error: {res} is not found or cannot be read; Helpdesk would download it")
    if not found.startswith(ROOT + "/"):
        sys.exit(f"Error: {res} resolved to {found}, not under {ROOT}")

def placeholder_zips_ok():
    # Each placeholder zip holds exactly one README text, as the build writes it. An unreadable zip
    # is a failed check, not a traceback.
    try:
        for zip_rel in ("corpora/brown.zip", "tokenizers/punkt_tab.zip"):
            with zipfile.ZipFile(os.path.join(ROOT, zip_rel)) as zf:
                if zf.namelist() != ["README.txt"]:
                    return False
                if not zf.read("README.txt").decode().startswith(PLACEHOLDER):
                    return False
    except Exception:
        return False
    return True


def punkt_tree_ok():
    # tokenizers/punkt_tab holds exactly the folder english, and english exactly the four empty files.
    punkt = os.path.join(ROOT, "tokenizers", "punkt_tab")
    if not os.path.isdir(punkt) or os.listdir(punkt) != ["english"]:
        return False
    english = os.path.join(punkt, "english")
    if not os.path.isdir(english) or sorted(os.listdir(english)) != sorted(PUNKT_EMPTY):
        return False
    return all(
        os.path.isfile(os.path.join(english, name)) and os.path.getsize(os.path.join(english, name)) == 0
        for name in PUNKT_EMPTY
    )


# (b) The real brown and punkt_tab data are absent, here and on every other path nltk searches.
absent_ok = not os.path.isdir(os.path.join(ROOT, "corpora", "brown"))
absent_ok = absent_ok and placeholder_zips_ok() and punkt_tree_ok()
for base in data.path:
    if os.path.abspath(base) == ROOT:
        continue
    for rel in ("corpora/brown", "corpora/brown.zip", "tokenizers/punkt_tab", "tokenizers/punkt_tab.zip"):
        absent_ok = absent_ok and not os.path.exists(os.path.join(base, rel))
if not absent_ok:
    sys.exit("Error: the brown or punkt_tab data is present, or a placeholder is not as the build writes it")

# (c) The tagger works offline and gives a noun for "reset my password", as Helpdesk get_nouns needs.
if not any(tag.startswith("NN") for _word, tag in TextBlob("reset my password").pos_tags):
    sys.exit("Error: pos_tags gives no noun for \"reset my password\"")

# (d) Noun phrases need brown, which is absent: TextBlob must raise MissingCorpusError.
try:
    TextBlob("reset my password").noun_phrases
except MissingCorpusError:
    pass
except Exception as exc:
    sys.exit(f"Error: noun_phrases raised {type(exc).__name__}, not MissingCorpusError")
else:
    sys.exit("Error: noun_phrases returned without MissingCorpusError")
print("nltk names resolve offline under " + ROOT + "; brown and punkt_tab are placeholders")
'
docker run --rm --network none --entrypoint "${PYTHON}" "${IMAGE}" -c "${offline_check}"

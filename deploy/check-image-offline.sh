#!/usr/bin/env bash
set -euo pipefail

# Offline proof for a built ACC Frappe image. deploy/build-image.sh calls it after the smoke test; it is
# not copied into the image. Every docker run uses --network none, so nothing can be downloaded.
#
#   bash deploy/check-image-offline.sh <image-tag>
#
#   1. `ps` exists. frappe/flow/daemon/lifecycle.py _is_daemon runs `ps -p <pid> -o args=` (P-121).
#   2. The NLTK data loads with no network, through the same presence calls that
#      helpdesk.search.download_corpus makes (P-104, P-131), from /usr/share/nltk_data.
#      TextBlob's pos_tags and noun_phrases then load the extracted data.

IMAGE="${1:?usage: check-image-offline.sh <image-tag>}"
PYTHON=/home/frappe/frappe-bench/env/bin/python

ps_out="$(docker run --rm --network none --entrypoint ps "${IMAGE}" -p 1 -o args=)" \
  || { echo "Error: ps is missing from the image" >&2; exit 1; }
[[ -n "${ps_out}" ]] || { echo "Error: ps printed nothing" >&2; exit 1; }
echo "ps -p 1 -o args= -> ${ps_out}"

offline_check='
import os
import sys

from nltk import data

ROOT = "/usr/share/nltk_data"
# helpdesk/search.py download_corpus (pinned commit) checks exactly these three zips.
ZIPS = ["taggers/averaged_perceptron_tagger_eng.zip", "tokenizers/punkt_tab.zip", "corpora/brown.zip"]
for res in ZIPS:
    data.find(res)  # LookupError here means download_corpus would download from the internet
    if not os.path.isfile(os.path.join(ROOT, res)):
        sys.exit(f"Error: {res} is not under {ROOT}")
for res in ("taggers/averaged_perceptron_tagger_eng", "tokenizers/punkt_tab", "corpora/brown"):
    found = str(data.find(res + "/"))
    if not found.startswith(ROOT + "/"):
        sys.exit(f"Error: {res} resolved to {found}")

from textblob import TextBlob

blob = TextBlob("reset my password")
if not blob.pos_tags:
    sys.exit("Error: pos_tags is empty")
blob.noun_phrases  # raises MissingCorpusError when brown is absent
print("nltk data loads offline from " + ROOT)
'
docker run --rm --network none --entrypoint "${PYTHON}" "${IMAGE}" -c "${offline_check}"

## Unreleased: image bakes the NLTK tagger and procps (P-104, P-121, P-131)

- The Frappe image carries the POS tagger `taggers/averaged_perceptron_tagger_eng` at `/usr/share/nltk_data`, pinned to one `nltk/nltk_data` commit and checked by sha256 in the build, so `bench migrate` and the scheduled corpus job do not download it. The other two names that Helpdesk search checks (`tokenizers/punkt_tab`, `corpora/brown`) are placeholder zips written by the build, not the NLTK packages, so Helpdesk downloads nothing (see [deploy/compose/Containerfile.ai-call-center](../deploy/compose/Containerfile.ai-call-center) and [deploy/pins.json](../deploy/pins.json)).
- `procps` is in the image, so `ps` exists for the flow-server PID check that runs on a leftover `daemon.pid`.
- [deploy/check-image-offline.sh](../deploy/check-image-offline.sh) runs in the image build with `--network none`. It proves `ps` exists and that the NLTK names resolve offline, with the placeholders as the build writes them.

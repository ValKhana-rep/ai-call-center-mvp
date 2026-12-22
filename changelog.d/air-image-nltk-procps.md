## Unreleased: image bakes NLTK data and procps (P-104, P-121, P-131)

- The Frappe image now carries the three NLTK packages that Helpdesk search checks (`taggers/averaged_perceptron_tagger_eng`, `tokenizers/punkt_tab`, `corpora/brown`) at `/usr/share/nltk_data`. They are pinned to one `nltk/nltk_data` commit and checked by sha256 in the build, so `bench migrate` and the scheduled corpus job no longer download them from the internet (see [deploy/compose/Containerfile.ai-call-center](../deploy/compose/Containerfile.ai-call-center) and [deploy/pins.json](../deploy/pins.json)).
- `procps` is in the image, so `ps` exists for the flow-server PID check that runs on a leftover `daemon.pid`.
- [deploy/check-image-offline.sh](../deploy/check-image-offline.sh) runs in the image build with `--network none`. It proves `ps` exists and that the NLTK data loads offline.

## Unreleased: image without unclear NLTK corpora (P-151)

- The Frappe image no longer fetches the NLTK `tokenizers/punkt_tab` and `corpora/brown` packages. Their licence terms are not yet cleared for a distributed image. The build writes placeholder zips with those names instead, so Helpdesk search finds them and downloads nothing. The POS tagger (`taggers/averaged_perceptron_tagger_eng`) stays the pinned, checksum-verified package (see [deploy/compose/Containerfile.ai-call-center](../deploy/compose/Containerfile.ai-call-center) and [deploy/pins.json](../deploy/pins.json)).
- Helpdesk search therefore has no noun phrases and falls back to single nouns.
- [deploy/check-image-offline.sh](../deploy/check-image-offline.sh) runs in the image build with `--network none`. It proves the placeholders are as the build writes them, that the tagger gives nouns, and that noun phrases raise `MissingCorpusError`.
- The third-party notices, the licence register and the licence lists now match this build.
- The download of the POS tagger retries transient server errors a bounded number of times, and a 404 or a repeated failure still stops the build.
- The Hub HTTPS root block refuses to apply, verify or roll back on a port other than the one its snapshot was taken for. The runbook lists every difference a normal success makes and says that guest calls stay off. The runbook and `deploy/README.md` section 16 say what must be repeated after a complete rollback.

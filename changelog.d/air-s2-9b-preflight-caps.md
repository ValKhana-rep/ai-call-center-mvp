## Unreleased: Voice harness preflight caps and ledger (S2-9b)

- Preflight reconciles the #120 spend cap (S2-9b): the next admission, the 300-minute cap, the healthy ledger, the L-27 model-window and L-28 admission evidence rows, a non-blocking STT warning, and the paid caller speech-to-text pin (`openai/whisper-large-v3-turbo`) with its cost in the plan estimate. Dispatch is allowed only when every blocking row passes. The printed report states that the ledger and admission caps do not meter STT spend.

// ACC shared call core, ES module entry (S2-1, W4). The implementation is acc-call-core.js, which
// sets globalThis.AccCall when it loads; this module re-exports that namespace for ESM consumers
// (the Wren website vendors this file and acc-call-core.js together, both hashed).
import "./acc-call-core.js";

export const AccCall = globalThis.AccCall;
export const STATES = AccCall.STATES;
export const createCall = AccCall.createCall;
export const formatElapsed = AccCall.formatElapsed;
export const mapState = AccCall.mapState;
export const parseRoomMetadata = AccCall.parseRoomMetadata;
export const frappeCall = AccCall.frappeCall;
export const requestRoomToken = AccCall.requestRoomToken;
export const secureContextError = AccCall.secureContextError;
export default AccCall;

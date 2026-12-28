// Where the shared modules' messages go. Claude Code keeps a hook's stderr
// in its debug log, so stderr is the default; an integration whose agent
// shows nobody its stderr sets a place of its own.

const toStderr = (line) => {
  process.stderr.write(`${line}\n`);
};

let sink = toStderr;

/**
 * Send every later message to ``write(line)``, or back to stderr when it is
 * null. ``write`` must be synchronous: log() catches what it throws, not the
 * rejection of a promise it returns.
 */
export function setLog(write) {
  sink = write ?? toStderr;
}

/** Write one message, a line without its line break. Never throws. */
export function log(line) {
  try {
    sink(line);
  } catch {
    // A message nobody can read is not worth failing the agent for.
  }
}

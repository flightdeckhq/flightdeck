//go:build !race

package mcpidentity

// raceEnabled reports a -race build, whose instrumentation makes the reading of a
// command many times slower; the test that times it is skipped under it.
const raceEnabled = false

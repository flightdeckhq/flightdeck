package processor

import (
	"strings"

	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
)

// The provider_metadata.query_source values of the requests that make up
// a session's own conversation, as Claude Code names them: sdk under
// claude -p and the Agent SDK, repl_main_thread* in a terminal, agent:* in
// a sub-agent. Ingestion's Claude Code dialect tells them apart by the same
// values to decide whether an API error is terminal.
const (
	querySourceSDK            = "sdk"
	querySourceREPLPrefix     = "repl_main_thread"
	querySourceSubagentPrefix = "agent:"
)

// namesSessionModel reports whether the event's model is its session's
// model and so replaces the stored one. It is not when the event reports a
// request outside the session's conversation, such as a compaction: Claude
// Code makes those in the background, often on a smaller model, and one of
// them can be the session's last. An event without a query_source is of
// the conversation; only Claude Code's calls have one.
func namesSessionModel(e consumer.EventPayload) bool {
	source, _ := e.ProviderMetadata["query_source"].(string)
	switch {
	case source == "":
		return true
	case e.ParentSessionID != "":
		return strings.HasPrefix(source, querySourceSubagentPrefix)
	}
	return source == querySourceSDK || strings.HasPrefix(source, querySourceREPLPrefix)
}

package genai

import (
	"encoding/json"
	"maps"
	"regexp"
	"slices"
	"strings"

	"github.com/flightdeckhq/flightdeck/api/mcpidentity"
)

// A request can hand its provider a credential so that a tool the
// provider runs can reach something: an MCP server's token and headers,
// the key of a search API, a secret for a domain a container may call.
// Content is stored as the framework sent it, except for these: each
// becomes redactedMessage, and the address of a server its shown form
// (ARCHITECTURE.md, Content Capture > Credentials for hosted tools). The
// sensor does the same to what it captures
// (sensor/flightdeck_sensor/interceptor/tool_credentials.py), and both
// pass the cases of contracts/tool_credentials_vectors.json.

// field is what a name in a tool's definition leads to: what replaces its
// value, or the fields inside it, of the object it holds or of each
// object in the list it holds. A name counts only there, whatever it is
// called elsewhere: a function's parameters can have any name.
type field struct {
	stored func(value any, server string) any
	inside fields
}

// fields are the fields of an object by bareName: Gemini's API takes both
// snake and camel case, and a server can let other capitals pass.
type fields map[string]field

func bareName(name string) string {
	return strings.ToLower(strings.NewReplacer("_", "", "-", "").Replace(name))
}

// at is a field whose credentials are inside it.
func at(inside fields) field { return field{inside: inside} }

// hidden is what stands for a credential. Null is none, and says so.
func hidden(value any, _ string) any {
	if value == nil {
		return nil
	}
	return redactedMessage
}

// hiddenHeaders is headers with every value replaced, since a key can be
// in any of them: a map, or a list of maps. Anything else is replaced
// whole.
func hiddenHeaders(value any, server string) any {
	switch x := value.(type) {
	case map[string]any:
		for name, v := range x {
			x[name] = hidden(v, server)
		}
		return x
	case []any:
		if slices.ContainsFunc(x, func(item any) bool { _, isMap := item.(map[string]any); return !isMap }) {
			return redactedMessage
		}
		for i := range x {
			x[i] = hiddenHeaders(x[i], server)
		}
		return x
	}
	return hidden(value, server)
}

// litellmGateway is how litellm's own MCP gateway is named in a URL's
// place, with the servers asked for (litellm_proxy/mcp/<names>). Any
// other text that is no URL could be a key put there by mistake.
var litellmGateway = regexp.MustCompile(`^litellm_proxy(/[\w.,-]+)*/?$`)

// shownAddress is the URL a tool connects to as it may be stored: it can
// hold a password, or a key in its query.
func shownAddress(value any, server string) any {
	address, isText := value.(string)
	if !isText {
		return hidden(value, server)
	}
	if litellmGateway.MatchString(address) {
		return address
	}
	return mcpidentity.ShownForm(address, mcpidentity.KindURL, server)
}

var (
	credential = field{stored: hidden}
	headers    = field{stored: hiddenHeaders}
	address    = field{stored: shownAddress}

	mcpServer = fields{
		"authorization":      credential,
		"authorizationtoken": credential,
		"headers":            headers,
		"serverurl":          address,
		"url":                address,
	}
	// mcpServerTypes are the types of an entry that names an MCP server:
	// OpenAI's, the Gemini Interactions API's, and that of Anthropic's
	// mcp_servers.
	mcpServerTypes = map[string]bool{"mcp": true, "mcpserver": true, "url": true}

	// container is OpenAI's, for its code interpreter and its shell.
	container = at(fields{"networkpolicy": at(fields{"domainsecrets": at(fields{"value": credential})})})
	search    = at(fields{"apikey": credential})
	keyString = at(fields{"apikeystring": credential})
	// googleAuth is the authConfig of Gemini's tools.
	googleAuth = at(fields{
		"apikey":       credential,
		"apikeyconfig": keyString,
		"oauthconfig":  at(fields{"accesstoken": credential}),
		"oidcconfig":   at(fields{"idtoken": credential}),
	})
	// hostedTool is an entry that is no MCP server.
	hostedTool = fields{
		"container":              container,
		"environment":            container,
		"mcpservers":             at(fields{"streamablehttptransport": at(mcpServer)}),
		"exaaisearch":            search,
		"parallelaisearch":       search,
		"exaaisearchconfig":      search,
		"parallelaisearchconfig": search,
		"googlemaps":             at(fields{"authconfig": googleAuth}),
		"retrieval": at(fields{"externalapi": at(fields{
			"apiauth":    at(fields{"apikeyconfig": keyString}),
			"authconfig": googleAuth,
			"endpoint":   address,
		})}),
	}
	// anyTool is an entry that says it is an MCP server, or has no type to
	// say what it is; another key can say that it is another tool, so its
	// fields stay.
	anyTool = func() fields {
		all := maps.Clone(hostedTool)
		maps.Copy(all, mcpServer)
		return all
	}()
)

// toolLists are the names under which an item of a conversation lists
// tools: OpenAI's additional_tools and tool_search_output and Gemini's
// system_input.
var toolLists = map[string]bool{"tools": true, "addedtools": true, "removedtools": true}

// messageParts are the names under which a message holds its parts.
var messageParts = map[string]bool{"parts": true, "content": true}

// withoutToolCredentials replaces, in a record's content, the credentials
// its request gives hosted tools: in the tool definitions, and in the
// messages that list tools. It changes the values it is given, which were
// read from the record for this content.
func withoutToolCredentials(content map[string]any) {
	if tools, ok := content[contentTools]; ok {
		content[contentTools] = storedTools(tools)
	}
	for _, key := range []string{contentInput, contentOutput} {
		hideInListedTools(content[key])
	}
}

// toolName is what a tool can be called.
var toolName = regexp.MustCompile(`^[\w.-]*$`)

// storedTools is a record's tool definitions as they may be stored: a
// list of definitions or a single one, each of which can be JSON in a
// string. A name alone stays. Any other text that is no JSON (one an
// exporter's length limit cut, or a language's own form of an object)
// cannot be looked into, so it is not stored.
func storedTools(value any) any {
	switch x := value.(type) {
	case []any:
		for i := range x {
			x[i] = storedTools(x[i])
		}
		return x
	case map[string]any:
		hideInTool(x, "")
		return x
	case string:
		if toolName.MatchString(x) {
			return x
		}
		inner := textValue(x)
		if _, isText := inner.(string); isText {
			return redactedMessage
		}
		before := jsonText(inner)
		after := jsonText(storedTools(inner))
		if before == after {
			return x // no credential in it: as it was sent
		}
		return after
	}
	return value
}

// jsonText is a JSON value written as text, with < and > as they are.
func jsonText(v any) string {
	var out strings.Builder
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	if enc.Encode(v) != nil {
		return redactedMessage
	}
	return strings.TrimSuffix(out.String(), "\n")
}

// hideInTool replaces the credentials in one tool's definition, and in
// those it lists: definitions can come wrapped as {"tools": [...]}.
// server is the name of what holds it, for an entry without its own.
func hideInTool(tool map[string]any, server string) {
	known := anyTool
	for name, v := range tool {
		if bareName(name) != "type" || v == nil {
			continue
		}
		if kind, _ := v.(string); mcpServerTypes[bareName(kind)] {
			known = anyTool
			break
		}
		known = hostedTool
	}
	hideFields(tool, known, server)
	hideInToolLists(tool, server, func(name string) bool { return name == "tools" })
}

// hideInToolLists replaces the credentials in the tools an object lists
// under the names isList takes. A text there is looked into when it is
// JSON, or was; any other is a tool's name.
func hideInToolLists(object map[string]any, server string, isList func(bareName string) bool) {
	server = serverName(object, server)
	for name, v := range object {
		if isList(bareName(name)) {
			object[name] = listedTools(v, server)
		}
	}
}

func listedTools(value any, server string) any {
	switch x := value.(type) {
	case []any:
		for i := range x {
			x[i] = listedTools(x[i], server)
		}
	case map[string]any:
		hideInTool(x, server)
	case string:
		if t := strings.TrimSpace(x); strings.HasPrefix(t, "{") || strings.HasPrefix(t, "[") {
			return storedTools(x)
		}
	}
	return value
}

// hideFields replaces known fields in an object. server is the name of
// the MCP server it belongs to, which an unreadable address is stored by.
func hideFields(object map[string]any, known fields, server string) {
	server = serverName(object, server)
	for name, v := range object {
		f, isKnown := known[bareName(name)]
		switch {
		case !isKnown:
		case f.stored != nil:
			object[name] = f.stored(v, server)
		default:
			hideInside(v, f.inside, server)
		}
	}
}

func hideInside(value any, known fields, server string) {
	switch x := value.(type) {
	case map[string]any:
		hideFields(x, known, server)
	case []any:
		for _, item := range x {
			hideInside(item, known, server)
		}
	}
}

// serverName is what an MCP server's entry calls it, else outer.
func serverName(object map[string]any, outer string) string {
	for _, want := range []string{"serverlabel", "name"} {
		for _, name := range slices.Sorted(maps.Keys(object)) {
			if s, isText := object[name].(string); isText && bareName(name) == want {
				return s
			}
		}
	}
	return outer
}

// hideInListedTools replaces the credentials in the tools that messages,
// and the parts of messages, list.
func hideInListedTools(value any) {
	switch x := value.(type) {
	case []any:
		for _, item := range x {
			hideInListedTools(item)
		}
	case map[string]any:
		hideInToolLists(x, "", func(name string) bool { return toolLists[name] })
		for name, v := range x {
			if messageParts[bareName(name)] {
				hideInListedTools(v)
			}
		}
	}
}

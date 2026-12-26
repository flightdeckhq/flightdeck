package connect

import (
	"fmt"
	"os"
	"os/user"
	"strings"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

// apiVar names the query API's address when it is not <server>/api.
const apiVar = "FLIGHTDECK_API_URL"

// unknownName stands for a user or a machine the system cannot name:
// ingestion refuses an event without one.
const unknownName = "unknown"

// billingAuto is the --billing-mode that goes back to detecting it. The
// saved file holds "" for it.
const billingAuto = "auto"

// billingModes are the values of --billing-mode.
var billingModes = []string{"metered", "subscription", "local", billingAuto}

// Shell is what the command read from its own environment, once, for the
// connectors that save a file: what they install reads that file and not
// the environment.
type Shell struct {
	// User is the operating system's user name without a Windows domain.
	User string
	// Hostname is FLIGHTDECK_HOSTNAME, "" when unset; Machine is the
	// machine's own name.
	Hostname, Machine string
	// API is FLIGHTDECK_API_URL as it was given, unchecked. It is set only
	// when the user named the server.
	API string
	// PromptsOff and ToolInputsOff are true when the variable turns that
	// content off.
	PromptsOff, ToolInputsOff bool
	// Version is this binary's version.
	Version string
}

// readShell reads what a connect needs of the environment, but for the
// token and the API's address, which go with --server.
func readShell(getenv func(string) string, version string) Shell {
	return Shell{
		User:          userName(getenv),
		Hostname:      strings.TrimSpace(getenv("FLIGHTDECK_HOSTNAME")),
		Machine:       machineName(),
		PromptsOff:    agentfiles.TurnedOff(getenv(agentfiles.CapturePromptsVar)),
		ToolInputsOff: agentfiles.TurnedOff(getenv(agentfiles.CaptureToolInputsVar)),
		Version:       version,
	}
}

// currentUser and hostname are the system's answers, replaced by tests.
var (
	currentUser = user.Current
	hostname    = os.Hostname
)

// userName is who runs the command. The variables are for a system that
// cannot say (a container's user with no entry), unknownName for one where
// they are unset too.
func userName(getenv func(string) string) string {
	name := ""
	if u, err := currentUser(); err == nil {
		name = u.Username
	}
	for _, v := range []string{"USER", "USERNAME"} {
		if strings.TrimSpace(name) == "" {
			name = getenv(v)
		}
	}
	name = strings.TrimSpace(name[strings.LastIndex(name, `\`)+1:])
	if name == "" {
		return unknownName
	}
	return name
}

func machineName() string {
	if name, err := hostname(); err == nil && strings.TrimSpace(name) != "" {
		return strings.TrimSpace(name)
	}
	return unknownName
}

// savedAgent is what planSaved needs to know of a connector.
type savedAgent struct {
	// id is the connector's id, which is also the flavor, and name its
	// display name.
	id, name string
	// ownTelemetry is true when content travels in the agent's own
	// telemetry, which no variable of ours reaches during a run.
	ownTelemetry bool
}

// planSaved returns the file to save for the agent: target over prev, the
// file saved before, nil for a first connect. What target does not name
// keeps its saved value. Agent, the connector's own part, is prev's.
//
// notice says what the plan's reader could not guess and goes with
// Plan.Notice, which is shown only with the plan's steps. warnings go in
// Plan.Warnings, of a plan with no step too: they are for every run.
//
// It is the one place that applies the rules of ARCHITECTURE.md, Coding
// agents > Saved choices, so every connector that keeps a file has them.
func planSaved(a savedAgent, prev *agentfiles.File, target Target) (f agentfiles.File, notice, warnings []string, err error) {
	sh, first := target.Shell, prev == nil
	if first {
		f = agentfiles.File{Server: DefaultServer, CapturePrompts: true, CaptureToolInputs: true}
	} else {
		f = *prev
	}
	f.Flavor, f.WrittenBy = a.id, sh.Version
	if f.User == "" || f.User == unknownName {
		f.User = sh.User
	}
	switch {
	case sh.Hostname != "":
		f.Hostname = sh.Hostname
	case f.Hostname == "" || f.Hostname == unknownName:
		f.Hostname = sh.Machine
	}

	if target.Server != "" {
		if !agentfiles.SameServer(target.Server, f.Server) {
			// The token and the API's address belong to the server before.
			f.Server, f.Token, f.API = target.Server, "", ""
		}
		switch {
		case target.Token == DevToken:
			f.Token = ""
		case target.Token != "":
			f.Token = target.Token
		case !target.Local && f.Token == "":
			return agentfiles.File{}, nil, nil, needsToken(target.Server)
		}
		// An API on another machine needs an access token: an empty one is
		// the development token, which only a server on this machine accepts.
		if sh.API != "" {
			api, local, err := checkURL(apiVar, sh.API)
			if err != nil {
				return agentfiles.File{}, nil, nil, err
			}
			if !local && f.Token == "" {
				return agentfiles.File{}, nil, nil, fmt.Errorf("%w; or unset %s, which names it", needsToken(api), apiVar)
			}
			f.API = api
			notice = append(notice, fmt.Sprintf("MCP policies are read from %s (%s).", api, apiVar))
			if !local && strings.HasPrefix(strings.ToLower(api), "http://") {
				warnings = append(warnings, fmt.Sprintf("%s (%s) is plain http:// and not this machine: the token travels to it unencrypted; use https:// across a network", api, apiVar))
			}
		} else if f.API != "" && f.Token == "" {
			// The saved address stays with its server, but this connect
			// replaced its token with the development one.
			if _, local, err := checkURL(apiVar, f.API); err != nil || !local {
				return agentfiles.File{}, nil, nil, fmt.Errorf("%w; or set %s to %s/api: the API's address was saved by an earlier connect",
					needsToken(f.API), apiVar, agentfiles.ServerBase(f.Server))
			}
		}
	}

	c := target.Choices
	switch {
	case c.Capture != nil:
		f.CapturePrompts, f.CaptureToolInputs = *c.Capture, *c.Capture
	case first && sh.PromptsOff:
		f.CapturePrompts, f.CaptureToolInputs = false, false
		notice = append(notice, fmt.Sprintf("Content is kept back, because %s turns it off in this shell; --capture records it.", agentfiles.CapturePromptsVar))
	case first && sh.ToolInputsOff:
		f.CaptureToolInputs = false
		notice = append(notice, fmt.Sprintf("Tool inputs are kept back, because %s turns them off in this shell; --capture records them.", agentfiles.CaptureToolInputsVar))
	}
	if a.ownTelemetry {
		for _, v := range []struct {
			name    string
			off, on bool
		}{{agentfiles.CapturePromptsVar, sh.PromptsOff, f.CapturePrompts}, {agentfiles.CaptureToolInputsVar, sh.ToolInputsOff, f.CaptureToolInputs}} {
			if v.off && v.on {
				warnings = append(warnings, fmt.Sprintf("%s=false has no effect on %s, whose content is recorded: use --no-capture", v.name, a.name))
			}
		}
	}
	if c.Enforce != nil {
		f.Enforcement = *c.Enforce
	}
	switch c.Billing {
	case "":
	case billingAuto:
		f.BillingMode = ""
	default:
		f.BillingMode = c.Billing
	}
	return f, notice, warnings, nil
}

// needsToken refuses a server beyond this machine given without a token.
func needsToken(server string) error {
	return usageError("%s is not on this machine, so it needs an access token (the dashboard's Settings > Access tokens, "+
		"or the one the server printed at its first start): give it with --token-file PATH or FLIGHTDECK_TOKEN", server)
}

// checkChoices refuses a choice that connect cannot save for c, naming the
// variable that does it, and returns the ones it can. Content on is what
// every integration does by itself, so asking for it is never refused.
func checkChoices(c Connector, asked Choices) (Choices, error) {
	traits := c.Traits()
	refuse := func(what, variable string) (Choices, error) {
		return Choices{}, usageError("flightdeck connect cannot %s for %s: set %s where %s starts; nothing changed", what, c.Name(), variable, c.Name())
	}
	if asked.Enforce != nil && !traits.Enforce {
		return refuse("turn stops on or off", agentfiles.EnforcementVar)
	}
	if asked.Capture != nil && !traits.Capture {
		if !*asked.Capture {
			return refuse("keep content back", agentfiles.CapturePromptsVar+"=false")
		}
		asked.Capture = nil
	}
	if asked.Billing != "" && !traits.Billing {
		return refuse("save a billing mode", "FLIGHTDECK_BILLING_MODE")
	}
	return asked, nil
}

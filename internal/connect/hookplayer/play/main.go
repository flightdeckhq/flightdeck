// Command play plays scenarios of Cursor to the hooks a hooks.json holds,
// for a check by hand:
//
//	go run ./internal/connect/hookplayer/play --hooks <hooks.json> tests/fixtures/agents/cursor-docs-2026-12-26/turns
//
// It prints what each hook answered and what Cursor makes of it. The hooks
// get this command's environment. No file is looked for: --hooks has to name
// one, so that nobody's own hooks run by accident.
package main

import (
	"context"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strings"

	"github.com/flightdeckhq/flightdeck/internal/connect/hookplayer"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	if err := run(ctx, os.Args[1:], os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "play:", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, args []string, out io.Writer) error {
	transports, err := hookplayer.CursorTransports()
	if err != nil {
		return err
	}
	var names []string
	for _, t := range transports {
		names = append(names, t.Name)
	}
	flags := flag.NewFlagSet("play", flag.ContinueOnError)
	hooks := flags.String("hooks", "", "the hooks.json to run, by its path")
	name := flags.String("transport", names[0], "how a payload reaches a command: "+strings.Join(names, "; "))
	if err := flags.Parse(args); err != nil {
		return err
	}
	if *hooks == "" || flags.NArg() == 0 {
		return fmt.Errorf("name a hooks.json with --hooks, and at least one scenario")
	}
	cursor := hookplayer.Cursor{HooksFile: *hooks}
	for _, t := range transports {
		if t.Name == *name {
			cursor.Transport = t
		}
	}
	if cursor.Transport.Name == "" {
		return fmt.Errorf("no transport %q here; there are: %s", *name, strings.Join(names, "; "))
	}
	for _, folder := range flags.Args() {
		steps, err := hookplayer.CursorSteps(folder)
		if err != nil {
			return err
		}
		outcomes, err := cursor.Play(ctx, steps)
		if err != nil {
			return err
		}
		_, _ = fmt.Fprintln(out, folder)
		for _, o := range outcomes {
			_, _ = fmt.Fprintf(out, "%8.3fs  %-20s %s\n", o.At.Seconds(), o.Event, describe(o))
		}
	}
	return nil
}

// describe says in one line what became of a step.
func describe(o hookplayer.Outcome) string {
	if o.Skipped {
		return "not reached"
	}
	var parts []string
	if o.Added {
		parts = append(parts, "after the refusal")
	}
	for _, r := range o.Runs {
		parts = append(parts, fmt.Sprintf("exit %d in %d ms: %s", r.Status, r.Took.Milliseconds(), strings.TrimSpace(r.Stdout+" "+r.Stderr)))
	}
	switch {
	case o.Asked:
		parts = append(parts, "REFUSED, since it wanted a person asked")
	case o.Refused:
		parts = append(parts, "REFUSED: "+o.Message)
	case len(o.Runs) == 0:
		parts = append(parts, "no hook")
	}
	return strings.Join(parts, "; ")
}

//go:build !unix

package main

import "os"

// appends is false where no service manager writes the server's log to a
// file, so no log is capped.
func appends(*os.File) bool { return false }

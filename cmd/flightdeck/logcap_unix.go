//go:build unix

package main

import (
	"os"

	"golang.org/x/sys/unix"
)

// appends reports whether f was opened for append, asked of the
// descriptor: launchd opened it, not this process.
func appends(f *os.File) bool {
	conn, err := f.SyscallConn()
	if err != nil {
		return false
	}
	var flags int
	var ferr error
	if err := conn.Control(func(fd uintptr) { flags, ferr = unix.FcntlInt(fd, unix.F_GETFL, 0) }); err != nil {
		return false
	}
	return ferr == nil && flags&unix.O_APPEND != 0
}

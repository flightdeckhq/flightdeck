//go:build !windows

package hookcmd

func windowsShortName(string) (string, error) { return "", ErrNoShortName }

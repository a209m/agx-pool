//go:build windows

package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
)

const (
	createNoWindow  = 0x08000000
	detachedProcess = 0x00000008
)

func findPythonBin() string {
	var candidates []string
	if localApp := os.Getenv("LOCALAPPDATA"); localApp != "" {
		for _, ver := range []string{"Python313", "Python312", "Python311", "Python310"} {
			candidates = append(candidates, filepath.Join(localApp, "Programs", "Python", ver, "pythonw.exe"))
			candidates = append(candidates, filepath.Join(localApp, "Programs", "Python", ver, "python.exe"))
		}
	}
	if p, err := exec.LookPath("pythonw.exe"); err == nil {
		candidates = append(candidates, p)
	}
	if p, err := exec.LookPath("python.exe"); err == nil {
		candidates = append(candidates, p)
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return c
		}
	}
	return "pythonw.exe"
}

func configureDetachedCmd(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: createNoWindow | detachedProcess,
		HideWindow:    true,
	}
}

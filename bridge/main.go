package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const maxNativePayload = 2 * 1024 * 1024

type daemonInfo struct {
	Port  int    `json:"port"`
	Token string `json:"token"`
	PID   int    `json:"pid"`
}

func poolDir() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "agx-pool"), nil
}

func readDaemonInfo() (*daemonInfo, error) {
	pd, err := poolDir()
	if err != nil {
		return nil, err
	}
	raw, err := os.ReadFile(filepath.Join(pd, "daemon.json"))
	if err != nil {
		return nil, err
	}
	raw = bytes.TrimPrefix(raw, []byte("\xef\xbb\xbf"))
	var info daemonInfo
	if err := json.Unmarshal(raw, &info); err != nil {
		return nil, err
	}
	if info.Port <= 0 || info.Token == "" {
		return nil, errors.New("invalid daemon.json")
	}
	return &info, nil
}

func healthCheck(client *http.Client, info *daemonInfo) bool {
	url := fmt.Sprintf("http://127.0.0.1:%d/health", info.Port)
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return false
	}
	req.Header.Set("Authorization", "Bearer "+info.Token)
	resp, err := client.Do(req)
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == 200
}

func findDaemonScript() (string, error) {
	var candidates []string
	if exe, err := os.Executable(); err == nil {
		candidates = append(candidates, filepath.Join(filepath.Dir(exe), "agx_pool_daemon.py"))
	}
	if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" {
		candidates = append(candidates, filepath.Join(xdg, "agx", "agx_pool_daemon.py"))
	}
	if home, err := os.UserHomeDir(); err == nil {
		candidates = append(candidates, filepath.Join(home, ".config", "agx", "agx_pool_daemon.py"))
	}
	for _, p := range candidates {
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			return p, nil
		}
	}
	if len(candidates) > 0 {
		return "", fmt.Errorf("missing %s", candidates[0])
	}
	return "", errors.New("missing agx_pool_daemon.py")
}

func ensureDaemon() (*daemonInfo, error) {
	healthClient := &http.Client{Timeout: 1500 * time.Millisecond}
	if info, err := readDaemonInfo(); err == nil && healthCheck(healthClient, info) {
		return info, nil
	}

	daemonScript, err := findDaemonScript()
	if err != nil {
		return nil, err
	}

	py := findPythonBin()
	cmd := exec.Command(py, daemonScript)
	configureDetachedCmd(cmd)
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("failed to start daemon (%s): %w", py, err)
	}
	_ = cmd.Process.Release()

	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(150 * time.Millisecond)
		if info, err := readDaemonInfo(); err == nil && healthCheck(healthClient, info) {
			return info, nil
		}
	}
	return nil, errors.New("agx_pool_daemon failed to become healthy within 10s")
}

func postJSON(timeout time.Duration, path string, body []byte) ([]byte, int, error) {
	for attempt := 0; attempt < 2; attempt++ {
		info, err := ensureDaemon()
		if err != nil {
			return nil, 0, err
		}
		url := fmt.Sprintf("http://127.0.0.1:%d%s", info.Port, path)
		req, err := http.NewRequest("POST", url, bytes.NewReader(body))
		if err != nil {
			return nil, 0, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+info.Token)
		client := &http.Client{Timeout: timeout}
		resp, err := client.Do(req)
		if err != nil {
			if attempt == 0 {
				time.Sleep(150 * time.Millisecond)
				continue
			}
			return nil, 0, err
		}
		respBody, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			return nil, resp.StatusCode, readErr
		}
		if resp.StatusCode == 401 && attempt == 0 {
			continue
		}
		return respBody, resp.StatusCode, nil
	}
	return nil, 0, errors.New("daemon request failed")
}

func runMCP() int {
	reader := bufio.NewReaderSize(os.Stdin, 1024*1024)
	writer := bufio.NewWriter(os.Stdout)
	for {
		line, err := reader.ReadBytes('\n')
		if len(line) > 0 {
			trimmed := bytes.TrimSpace(bytes.TrimPrefix(line, []byte("\xef\xbb\xbf")))
			if len(trimmed) > 0 {
				resp, code, postErr := postJSON(10*time.Minute, "/mcp", trimmed)
				if postErr != nil {
					var obj map[string]any
					var reqID any
					if json.Unmarshal(trimmed, &obj) == nil {
						reqID = obj["id"]
					}
					errMsg := map[string]any{
						"jsonrpc": "2.0",
						"id":      reqID,
						"error":   map[string]any{"code": -32000, "message": postErr.Error()},
					}
					b, _ := json.Marshal(errMsg)
					_, _ = writer.Write(b)
					_ = writer.WriteByte('\n')
					_ = writer.Flush()
				} else if code != http.StatusNoContent && len(bytes.TrimSpace(resp)) > 0 {
					_, _ = writer.Write(bytes.TrimSpace(resp))
					_ = writer.WriteByte('\n')
					_ = writer.Flush()
				}
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return 0
			}
			return 1
		}
	}
}

func writeFramedError(msg string) {
	b, _ := json.Marshal(map[string]any{"ok": false, "error": msg})
	var lenBuf [4]byte
	binary.LittleEndian.PutUint32(lenBuf[:], uint32(len(b)))
	_, _ = os.Stdout.Write(lenBuf[:])
	_, _ = os.Stdout.Write(b)
}

func runNativeHost() int {
	var lenBuf [4]byte
	_, err := io.ReadFull(os.Stdin, lenBuf[:])
	if err != nil {
		if errors.Is(err, io.EOF) {
			return 0
		}
		writeFramedError("Failed to read native message header: " + err.Error())
		return 1
	}
	msgLen := binary.LittleEndian.Uint32(lenBuf[:])
	if msgLen == 0 || msgLen > maxNativePayload {
		writeFramedError(fmt.Sprintf("Invalid native message length: %d", msgLen))
		return 1
	}
	payload := make([]byte, msgLen)
	if _, err := io.ReadFull(os.Stdin, payload); err != nil {
		writeFramedError("Truncated native message payload: " + err.Error())
		return 1
	}

	resp, _, postErr := postJSON(95*time.Second, "/native-sync", payload)
	if postErr != nil {
		writeFramedError("Couldn't reach local agx daemon: " + postErr.Error())
		return 0
	}
	resp = bytes.TrimSpace(resp)
	if len(resp) == 0 || resp[0] != '{' {
		writeFramedError("Invalid response from agx daemon.")
		return 0
	}
	var outLen [4]byte
	binary.LittleEndian.PutUint32(outLen[:], uint32(len(resp)))
	_, _ = os.Stdout.Write(outLen[:])
	_, _ = os.Stdout.Write(resp)
	return 0
}

func runCLI(args []string) int {
	sub := "status"
	if len(args) > 0 {
		sub = strings.ToLower(strings.TrimSpace(args[0]))
	}
	req := map[string]any{"sub": sub}
	switch sub {
	case "status":
		verify := false
		for _, a := range args[1:] {
			if a == "--verify" {
				verify = true
			}
		}
		req["verify"] = verify
	case "add-stdin":
		label := ""
		for i := 1; i < len(args); i++ {
			if args[i] == "--label" && i+1 < len(args) {
				label = args[i+1]
				i++
			}
		}
		rawBytes, _ := io.ReadAll(os.Stdin)
		req["raw"] = string(rawBytes)
		req["label"] = label
	case "switch":
		if len(args) > 1 {
			req["account_id"] = args[1]
		}
		for _, a := range args[2:] {
			if a == "--reset" {
				req["reset_cooldown"] = true
			}
		}
	case "remove":
		if len(args) > 1 {
			req["account_id"] = args[1]
		}
	}

	b, _ := json.Marshal(req)
	resp, _, err := postJSON(90*time.Second, "/cli", b)
	if err != nil {
		out, _ := json.Marshal(map[string]any{"ok": false, "error": err.Error()})
		fmt.Println(string(out))
		return 1
	}
	fmt.Println(string(bytes.TrimSpace(resp)))
	var parsed map[string]any
	if json.Unmarshal(resp, &parsed) == nil {
		if ok, exists := parsed["ok"].(bool); exists && !ok {
			return 1
		}
	}
	return 0
}

func main() {
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "mcp":
			os.Exit(runMCP())
		case "cli":
			os.Exit(runCLI(os.Args[2:]))
		case "native-host":
			os.Exit(runNativeHost())
		}
	}
	os.Exit(runNativeHost())
}

package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

const probeCommand = `echo "✅ SSH to ServerB ($(hostname)) OK"`
const probeReply = "SSH to ServerB (isolated-fixture) OK"

func TestPatrolFingerprint(t *testing.T) {
	host := newHostSigner(t)
	otherHost := newHostSigner(t)
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	authorizedKey, err := ssh.NewPublicKey(public)
	if err != nil {
		t.Fatal(err)
	}
	privateBlock, err := ssh.MarshalPrivateKey(private, "isolated patrol fixture")
	if err != nil {
		t.Fatal(err)
	}
	clientPath, err := filepath.Abs("drone-ssh-1.8.1-linux-amd64")
	if err != nil {
		t.Fatal(err)
	}

	for _, test := range []struct {
		name        string
		pinnedKey   ssh.PublicKey
		expectProbe bool
	}{
		{"matching_fingerprint", host.PublicKey(), true},
		{"wrong_fingerprint", otherHost.PublicKey(), false},
	} {
		t.Run(test.name, func(t *testing.T) {
			var authAttempts atomic.Int32
			config := &ssh.ServerConfig{PublicKeyCallback: func(meta ssh.ConnMetadata, key ssh.PublicKey) (*ssh.Permissions, error) {
				authAttempts.Add(1)
				if meta.User() != "fixture" || string(key.Marshal()) != string(authorizedKey.Marshal()) {
					return nil, errors.New("unexpected fixture identity")
				}
				return nil, nil
			}}
			config.AddHostKey(host)
			listener, err := net.Listen("tcp4", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer listener.Close()
			reply := make(chan fixtureResult, 1)
			go func() { reply <- runFixture(listener, config) }()

			ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, clientPath)
			cmd.Env = []string{
				"HOME=" + t.TempDir(), "PATH=/usr/bin:/bin", "GITHUB=true",
				"INPUT_HOST=127.0.0.1",
				fmt.Sprintf("INPUT_PORT=%d", listener.Addr().(*net.TCPAddr).Port),
				"INPUT_USERNAME=fixture",
				"INPUT_KEY=" + string(pem.EncodeToMemory(privateBlock)),
				"INPUT_FINGERPRINT=" + ssh.FingerprintSHA256(test.pinnedKey),
				"INPUT_TIMEOUT=10s", "INPUT_COMMAND_TIMEOUT=15s", "INPUT_SCRIPT=" + probeCommand,
			}
			output, clientErr := cmd.CombinedOutput()
			// Bound failures where the client never reached the loopback listener.
			listener.Close()
			var observed fixtureResult
			select {
			case observed = <-reply:
			case <-ctx.Done():
				t.Fatal("fixture did not return")
			}
			switch {
			case test.expectProbe:
				if clientErr != nil || observed.err != nil || observed.command != probeCommand ||
					!strings.Contains(string(output), probeReply) || authAttempts.Load() == 0 {
					t.Fatalf("expected successful authenticated probe, client=%v fixture=%v auth=%d",
						clientErr, observed.err, authAttempts.Load())
				}
			default:
				if clientErr == nil || !strings.Contains(strings.ToLower(string(output)), "fingerprint mismatch") ||
					observed.command != "" || authAttempts.Load() != 0 {
					t.Fatalf("expected rejection before user authentication, client=%v fixture=%v auth=%d",
						clientErr, observed.err, authAttempts.Load())
				}
			}
			t.Logf("loopback fixture, authentication callbacks=%d, command received=%t", authAttempts.Load(), observed.command != "")
		})
	}
}

func newHostSigner(t *testing.T) ssh.Signer {
	t.Helper()
	private, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := ssh.NewSignerFromKey(private)
	if err != nil {
		t.Fatal(err)
	}
	return signer
}

type fixtureResult struct {
	command string
	err     error
}

func runFixture(listener net.Listener, config *ssh.ServerConfig) fixtureResult {
	socket, err := listener.Accept()
	if err != nil {
		return fixtureResult{err: err}
	}
	defer socket.Close()
	if err := socket.SetDeadline(time.Now().Add(10 * time.Second)); err != nil {
		return fixtureResult{err: err}
	}
	conn, channels, requests, err := ssh.NewServerConn(socket, config)
	if err != nil {
		return fixtureResult{err: err}
	}
	defer conn.Close()
	go ssh.DiscardRequests(requests)
	channel, ok := <-channels
	if !ok || channel.ChannelType() != "session" {
		return fixtureResult{err: errors.New("missing fixture session")}
	}
	session, commands, err := channel.Accept()
	if err != nil {
		return fixtureResult{err: err}
	}
	defer session.Close()
	command, ok := <-commands
	if !ok || command.Type != "exec" {
		return fixtureResult{err: errors.New("missing fixture command")}
	}
	var payload struct{ Command string }
	if err := ssh.Unmarshal(command.Payload, &payload); err != nil {
		return fixtureResult{err: err}
	}
	if err := command.Reply(true, nil); err != nil {
		return fixtureResult{err: err}
	}
	if _, err := io.WriteString(session, probeReply+"\n"); err != nil {
		return fixtureResult{err: err}
	}
	_, err = session.SendRequest("exit-status", false, ssh.Marshal(struct{ Status uint32 }{Status: 0}))
	return fixtureResult{command: payload.Command, err: err}
}

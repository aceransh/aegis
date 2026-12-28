package main

import (
	"strings"
	"testing"
)

func TestProcessFinishesANormalJob(t *testing.T) {
	if err := process("spam"); err != nil {
		t.Errorf("expected success, got %v", err)
	}
}

func TestProcessRejectsAnOversizedPayload(t *testing.T) {
	if err := process(strings.Repeat("x", maxPayloadBytes+1)); err == nil {
		t.Error("expected an error")
	}
}

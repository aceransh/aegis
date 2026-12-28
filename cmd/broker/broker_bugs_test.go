package main

// Each test here failed before its bug was fixed (see docs/LEARNINGS.md, "Corrections
// and Open Bugs").

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/aceransh/aegis/internal/models"
	"github.com/aceransh/aegis/internal/testutil"
	"github.com/google/uuid"
)

func newAPI(t *testing.T) (*sql.DB, *Server, *httptest.Server) {
	conn := testutil.NewTestDB(t)
	srv := NewServer(conn)

	mux := http.NewServeMux()
	mux.HandleFunc("/enqueue", srv.handleEnqueue)
	mux.HandleFunc("/poll", srv.handlePoll)
	mux.HandleFunc("/fail", srv.handleFail)
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)

	return conn, srv, ts
}

func enqueue(t *testing.T, url, key, body string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, url+"/enqueue", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()

	var out struct {
		JobID string `json:"job_id"`
	}
	json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out.JobID
}

// pollAsync long-polls in the background and reports the status, or 0 if the request
// was still waiting when ctx ended.
func pollAsync(ctx context.Context, url string) <-chan int {
	done := make(chan int, 1)
	go func() {
		req, _ := http.NewRequestWithContext(ctx, http.MethodPost, url+"/poll",
			strings.NewReader(`{"worker_id":"poller"}`))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			done <- 0
			return
		}
		resp.Body.Close()
		done <- resp.StatusCode
	}()
	return done
}

func insertJob(t *testing.T, conn *sql.DB, state models.JobState, attempts int, leaseExpiresAt int64) string {
	t.Helper()
	id := uuid.NewString()
	_, err := conn.Exec(`
		INSERT INTO Jobs (id, payload, state, lease_owner, lease_id, lease_expires_at, attempts)
		VALUES ($1, 'test_job', $2, 'w', 1, $3, $4)`, id, state, leaseExpiresAt, attempts)
	if err != nil {
		t.Fatal("failed to insert job: ", err)
	}
	return id
}

func jobState(t *testing.T, conn *sql.DB, id string) (state string, attempts int) {
	t.Helper()
	err := conn.QueryRow("SELECT state, attempts FROM Jobs WHERE id = $1", id).Scan(&state, &attempts)
	if err != nil {
		t.Fatal("query failed: ", err)
	}
	return state, attempts
}

func TestIdempotencyKeyIsFreedWhenTheRequestFails(t *testing.T) {
	_, _, ts := newAPI(t)

	if code, _ := enqueue(t, ts.URL, "key-1", "not json"); code != http.StatusBadRequest {
		t.Fatalf("bad body: expected 400, got %d", code)
	}
	if code, _ := enqueue(t, ts.URL, "key-1", `{"payload":"a"}`); code != http.StatusOK {
		t.Errorf("retry with the same key: expected 200, got %d", code)
	}
}

func TestIdempotentRetryReturnsTheSameJob(t *testing.T) {
	conn, _, ts := newAPI(t)

	_, first := enqueue(t, ts.URL, "key-2", `{"payload":"a"}`)
	code, second := enqueue(t, ts.URL, "key-2", `{"payload":"a"}`)

	if code != http.StatusOK || first == "" || first != second {
		t.Errorf("expected the same job id, got %q then %q (%d)", first, second, code)
	}
	var jobs int
	conn.QueryRow("SELECT count(*) FROM Jobs").Scan(&jobs)
	if jobs != 1 {
		t.Errorf("expected 1 job, got %d", jobs)
	}
}

func TestExpiredLeaseCountsAsAnAttempt(t *testing.T) {
	conn, srv, _ := newAPI(t)
	past := time.Now().Unix() - 1
	first := insertJob(t, conn, models.StateLeased, 0, past)
	last := insertJob(t, conn, models.StateLeased, 2, past) // max_tries is 3

	srv.Sweep()

	if state, attempts := jobState(t, conn, first); state != "QUEUED" || attempts != 1 {
		t.Errorf("first expiry: expected QUEUED/1, got %s/%d", state, attempts)
	}
	if state, attempts := jobState(t, conn, last); state != "DEAD" || attempts != 3 {
		t.Errorf("last expiry: expected DEAD/3, got %s/%d", state, attempts)
	}
}

func TestSweepWakesOnePollerPerRequeuedJob(t *testing.T) {
	conn, srv, ts := newAPI(t)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	pollers := []<-chan int{pollAsync(ctx, ts.URL), pollAsync(ctx, ts.URL), pollAsync(ctx, ts.URL)}
	time.Sleep(300 * time.Millisecond) // let them all start waiting

	for range pollers {
		insertJob(t, conn, models.StateLeased, 0, time.Now().Unix()-1)
	}
	srv.Sweep()

	for i, done := range pollers {
		if code := <-done; code != http.StatusOK {
			t.Errorf("poller %d: expected a job, got status %d", i, code)
		}
	}
}

func TestWaitingPollerGetsAFailedJobWhenItsRetryIsDue(t *testing.T) {
	conn, _, ts := newAPI(t)
	id := insertJob(t, conn, models.StateLeased, 0, time.Now().Unix()+30)

	ctx, cancel := context.WithTimeout(context.Background(), 9*time.Second) // first retry is <= 5s
	defer cancel()
	done := pollAsync(ctx, ts.URL)
	time.Sleep(300 * time.Millisecond)

	body := `{"worker_id":"w","job_id":"` + id + `","lease_id":1}`
	resp, err := http.Post(ts.URL+"/fail", "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()

	if code := <-done; code != http.StatusOK {
		t.Errorf("expected the retried job, got status %d", code)
	}
}

// Holding the lock stops the poller at its next lock, which pins down the window the
// bug needed: a job and its signal arriving after the poller looked but before it slept.
func TestNewJobIsNotMissedByAPollerAboutToWait(t *testing.T) {
	conn, srv, ts := newAPI(t)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	srv.jobsMu.Lock()
	done := pollAsync(ctx, ts.URL)
	time.Sleep(300 * time.Millisecond)
	insertJob(t, conn, models.StateQueued, 0, 0)
	srv.jobCond.Signal()
	srv.jobsMu.Unlock()

	if code := <-done; code != http.StatusOK {
		t.Errorf("poller slept through a new job (status %d)", code)
	}
}

func TestAbandonedPollDoesNotLeaseAJob(t *testing.T) {
	conn, _, ts := newAPI(t)

	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	<-pollAsync(ctx, ts.URL) // the client gives up
	time.Sleep(200 * time.Millisecond)

	_, id := enqueue(t, ts.URL, "", `{"payload":"a"}`)
	time.Sleep(300 * time.Millisecond)

	if state, _ := jobState(t, conn, id); state != "QUEUED" {
		t.Errorf("expected QUEUED, got %s (leased to a worker that left)", state)
	}
}

func TestDuplicateOfAnInFlightRequestGets409(t *testing.T) {
	conn, _, ts := newAPI(t)

	// Stand in for a first request that is still running: hold its claim on the key.
	first, err := conn.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer first.Rollback()
	if _, err := first.Exec("SELECT pg_advisory_xact_lock(hashtext('key-3'))"); err != nil {
		t.Fatal(err)
	}

	if code, _ := enqueue(t, ts.URL, "key-3", `{"payload":"a"}`); code != http.StatusConflict {
		t.Errorf("while in flight: expected 409, got %d", code)
	}
	first.Rollback() // the first request fails
	if code, _ := enqueue(t, ts.URL, "key-3", `{"payload":"a"}`); code != http.StatusOK {
		t.Errorf("after it fails: expected 200, got %d", code)
	}
}

func TestStopReleasesWaitingPollers(t *testing.T) {
	_, srv, ts := newAPI(t)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	done := pollAsync(ctx, ts.URL)
	time.Sleep(300 * time.Millisecond)
	srv.Stop()

	if code := <-done; code != http.StatusNoContent {
		t.Errorf("expected 204, got %d", code)
	}
}

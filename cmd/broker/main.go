package main

import (
	"context"
	"crypto/subtle"
	"database/sql"
	"encoding/json"
	"fmt"
	"log"
	"math/rand"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/aceransh/aegis/internal/db"
	"github.com/aceransh/aegis/internal/models"
	"github.com/google/uuid"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

var (
	jobsEnqueuedMetric = prometheus.NewCounter(prometheus.CounterOpts{
		Name: "task_queue_jobs_enqueued_total",
		Help: "Total number of jobs succesfully enqueued",
	})
	jobsAckedMetric = prometheus.NewCounter(prometheus.CounterOpts{
		Name: "task_queue_jobs_acked_total",
		Help: "Total number of jobs succesfully acknowledged",
	})
	jobsFailedMetric = prometheus.NewCounter(prometheus.CounterOpts{
		Name: "task_queue_jobs_failed_total",
		Help: "Total number of job fails recorded",
	})
)

type Server struct {
	db      *sql.DB
	jobsMu  sync.Mutex
	jobCond *sync.Cond

	// Both guarded by jobsMu. generation goes up every time new work appears, so a
	// poller can tell that something arrived after it looked and before it slept.
	generation uint64
	closing    bool
}

func NewServer(db *sql.DB) *Server {
	server := &Server{db: db}
	server.jobCond = sync.NewCond(&server.jobsMu)
	return server
}

// notify wakes up to n waiting pollers. Call it only after the commit that made the
// jobs visible.
func (s *Server) notify(n int) {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()

	s.generation++
	for i := 0; i < n; i++ {
		s.jobCond.Signal()
	}
}

// wakeAll makes every waiting poller re-check whether it should still be waiting.
func (s *Server) wakeAll() {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()

	s.jobCond.Broadcast()
}

// Stop releases every waiting /poll, so a shutdown doesn't have to outlast them.
func (s *Server) Stop() {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()

	s.closing = true
	s.jobCond.Broadcast()
}

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	fmt.Fprintln(w, "ok")
}

func (s *Server) handleEnqueue(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	var req models.EnqueueRequest
	err := json.NewDecoder(r.Body).Decode(&req)
	if err != nil {
		log.Println("Request error: ", err)
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	var id string = uuid.NewString()

	tx, err := s.db.Begin()
	if err != nil {
		log.Println("Error with db.DB.Begin(): ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	defer tx.Rollback()

	idemKey := r.Header.Get("Idempotency-Key")
	if idemKey != "" {
		// The claim on a key is a lock that lives as long as this transaction, so a
		// failed request or a crashed broker frees it. Two keys with the same hash
		// would only cause a spurious 409, which the client retries.
		var claimed bool
		err = tx.QueryRow("SELECT pg_try_advisory_xact_lock(hashtext($1))", idemKey).Scan(&claimed)
		if err != nil {
			log.Println("Idempotency lock error:", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		if !claimed { // another request with this key is still in progress
			w.WriteHeader(http.StatusConflict)
			return
		}

		var existingJobID sql.NullString
		err = tx.QueryRow("SELECT job_id FROM Idems WHERE idem_key = $1 AND status = 'COMPLETED'", idemKey).Scan(&existingJobID)
		if err == nil {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"job_id":"%s"}`, existingJobID.String)
			return
		}
		if err != sql.ErrNoRows {
			log.Println("Query idempotency error:", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
	}

	_, err = tx.Exec("INSERT INTO Jobs (id, payload, state) VALUES ($1, $2, $3)", id, req.Payload, models.StateQueued)
	if err != nil {
		log.Println("Failed to insert job: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	// Saved in the same transaction as the job, so the key and the job exist together
	// or not at all. The upsert also repairs a key an older build left PENDING.
	if idemKey != "" {
		_, err = tx.Exec(`
			INSERT INTO Idems (idem_key, status, job_id) VALUES ($1, 'COMPLETED', $2)
			ON CONFLICT (idem_key) DO UPDATE SET status = 'COMPLETED', job_id = $2`, idemKey, id)
		if err != nil {
			log.Println("Failed to save idem_key: ", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
	}

	err = tx.Commit()
	if err != nil {
		log.Println("Failed to commit tx: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	s.notify(1)

	jobsEnqueuedMetric.Inc()

	logEvent("job_enqueued", map[string]interface{}{
		"job_id":          id,
		"payload_len":     len(req.Payload),
		"idempotency_key": idemKey,
	})

	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"job_id":"%s"}`, id)
}

func (s *Server) handlePoll(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	var req models.PollRequest
	err := json.NewDecoder(r.Body).Decode(&req)
	if err != nil || req.WorkerID == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	ctx := r.Context()
	deadline := time.Now().Add(30 * time.Second)

	// A sleeping poller can't watch a clock or a connection, so both wake it.
	timer := time.AfterFunc(time.Until(deadline), s.wakeAll)
	defer timer.Stop()
	stopWatching := context.AfterFunc(ctx, s.wakeAll)
	defer stopWatching()

	for {
		// Read before looking: anything that arrives after this changes generation.
		s.jobsMu.Lock()
		seen, closing := s.generation, s.closing
		s.jobsMu.Unlock()

		if closing {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if ctx.Err() != nil { // the worker left: don't lease it a job
			s.jobsMu.Lock()
			s.jobCond.Signal() // pass on a wake-up this request may have used up
			s.jobsMu.Unlock()
			return
		}

		now := time.Now().Unix()
		var job models.Job

		err := s.db.QueryRow(`
				UPDATE Jobs 
				SET state = 'LEASED', lease_owner = $1, lease_expires_at = $2, lease_id = lease_id + 1 
				WHERE id = (
					SELECT id from Jobs 
					WHERE state = 'QUEUED' AND (next_available_at = 0 OR next_available_at <= $3) 
					FOR UPDATE SKIP LOCKED LIMIT 1
				) RETURNING id, payload, attempts, max_tries, lease_id, state, lease_owner, lease_expires_at;
			`, req.WorkerID, now+30, now).Scan(&job.ID, &job.Payload, &job.Attempts, &job.MaxTries, &job.LeaseID, &job.State, &job.LeaseOwner, &job.LeaseExpiresAt)
		//this basically just takes the first available job that isn't being looked at by another worker and set it to leased and gives it all its fields lol

		switch err {
		case nil:
			logEvent("job_leased", map[string]interface{}{
				"job_id":           job.ID,
				"worker_id":        req.WorkerID,
				"lease_id":         job.LeaseID,
				"lease_expires_at": job.LeaseExpiresAt,
			})
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(job)
			return

		case sql.ErrNoRows:
			//when no job available
			if !time.Now().Before(deadline) {
				w.WriteHeader(http.StatusNoContent)
				return
			}

			s.jobsMu.Lock()
			for s.generation == seen && !s.closing && ctx.Err() == nil && time.Now().Before(deadline) {
				s.jobCond.Wait()
			}
			s.jobsMu.Unlock()

		default:
			log.Println("Failed to poll for job: ", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
	}
}

func (s *Server) handleAck(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	var req models.AckRequest
	err := json.NewDecoder(r.Body).Decode(&req)
	if err != nil || req.WorkerID == "" || req.JobID == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	tx, err := s.db.Begin() //setup a transaction
	if err != nil {
		log.Println("Error with db.Begin(): ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	defer tx.Rollback()

	var job models.Job

	err = tx.QueryRow(`
		SELECT id, state, COALESCE(lease_owner, ''), lease_id, COALESCE(lease_expires_at, 0) 
		FROM jobs 
		WHERE id = $1 FOR UPDATE
		`, req.JobID).Scan(&job.ID, &job.State, &job.LeaseOwner, &job.LeaseID, &job.LeaseExpiresAt)
	if err != nil {
		if err == sql.ErrNoRows {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		log.Println("Error with tx query: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	if job.State == models.StateDone { //already been acked
		w.WriteHeader(http.StatusOK)
		return
	}

	if job.State != models.StateLeased || job.LeaseOwner != req.WorkerID { //if either the state isn't leased or the leaseowner doesn't match the worker id from the request
		logEvent("ack_rejected", map[string]interface{}{
			"job_id":      job.ID,
			"reason":      "not_current_lease_owner",
			"worker_id":   req.WorkerID,
			"lease_owner": job.LeaseOwner,
		})
		w.WriteHeader(http.StatusConflict)
		return
	}

	if req.LeaseID != job.LeaseID { //if the leased ids don't match
		logEvent("ack_rejected", map[string]interface{}{
			"job_id":           job.ID,
			"reason":           "stale_lease_id",
			"worker_lease_id":  req.LeaseID,
			"current_lease_id": job.LeaseID,
		})
		w.WriteHeader(http.StatusConflict)
		return
	}

	if job.LeaseExpiresAt <= time.Now().Unix() { //if the job has already expired we can't let a worker /ack it
		logEvent("ack_rejected", map[string]interface{}{
			"job_id":           job.ID,
			"reason":           "lease_expired",
			"lease_expires_at": job.LeaseExpiresAt,
			"now":              time.Now().Unix(),
		})
		w.WriteHeader(http.StatusConflict)
		return
	}

	//mark done
	_, err = tx.Exec(`
		UPDATE Jobs
		SET state=$1, lease_owner='', lease_expires_at=0
		WHERE id=$2
		`, models.StateDone, req.JobID)
	if err != nil {
		log.Println("Failed to update job fields: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return // This triggers defer tx.Rollback()
	}

	err = tx.Commit()
	if err != nil {
		log.Println("Failed to commit tx: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return // This triggers defer tx.Rollback()
	}

	jobsAckedMetric.Inc()

	logEvent("job_acked", map[string]interface{}{
		"job_id":    job.ID,
		"worker_id": req.WorkerID,
		"lease_id":  req.LeaseID,
	})

	w.WriteHeader(http.StatusOK)

}

func (s *Server) handleFail(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	var req models.FailRequest
	err := json.NewDecoder(r.Body).Decode(&req)
	if err != nil || req.WorkerID == "" || req.JobID == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	tx, err := s.db.Begin() //setup a transaction
	if err != nil {
		log.Println("Error with db.Begin(): ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	defer tx.Rollback()

	var job models.Job

	err = tx.QueryRow(`
		SELECT id, state, COALESCE(lease_owner, ''), lease_id, COALESCE(lease_expires_at, 0), max_tries, attempts 
		FROM jobs 
		WHERE id = $1 FOR UPDATE
		`, req.JobID).Scan(&job.ID, &job.State, &job.LeaseOwner, &job.LeaseID, &job.LeaseExpiresAt, &job.MaxTries, &job.Attempts)
	if err != nil {
		if err == sql.ErrNoRows {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		log.Println("Error with tx query: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	if job.State == models.StateDone {
		w.WriteHeader(http.StatusOK)
		return
	}

	// Must be leased to this worker and has to be in the leased state
	if job.State != models.StateLeased || job.LeaseOwner != req.WorkerID {
		w.WriteHeader(http.StatusConflict)
		return
	}

	if req.LeaseID != job.LeaseID {
		w.WriteHeader(http.StatusConflict)
		return
	}

	// Must not be expired
	now := time.Now().Unix()
	if job.LeaseExpiresAt <= now {
		w.WriteHeader(http.StatusConflict)
		return
	}

	// Record failure
	job.Attempts++
	var delay int64

	// Too many tries => DEAD (DLQ behavior)
	if job.Attempts >= job.MaxTries {
		job.State = models.StateDead
		job.LeaseOwner = ""
		job.LeaseExpiresAt = 0
		job.NextAvailableAt = 0

	} else {

		// Retry later with backoff + full jitter
		delay = retryDelaySeconds(job.Attempts)

		job.State = models.StateQueued
		job.LeaseOwner = ""
		job.LeaseExpiresAt = 0
		job.NextAvailableAt = now + delay
	}
	_, err = tx.Exec(`
		Update Jobs SET state=$1, lease_owner=$2,
		lease_expires_at=$3, next_available_at=$4, attempts=$5
		WHERE id=$6`, job.State, job.LeaseOwner, job.LeaseExpiresAt, job.NextAvailableAt, job.Attempts, req.JobID)
	if err != nil {
		log.Println("Failed to update job fields: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return // This triggers defer tx.Rollback()
	}

	err = tx.Commit()
	if err != nil {
		log.Println("Failed to commit tx: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return // This triggers defer tx.Rollback()
	}

	jobsFailedMetric.Inc()

	// Nothing else would wake a sleeping poller when the backoff ends. The timer is
	// lost on restart, but every poll looks again within 30 seconds anyway.
	if job.State == models.StateQueued {
		time.AfterFunc(time.Duration(delay)*time.Second, func() { s.notify(1) })
	}

	// Logged only after the commit: the CloudWatch metric filters count these lines,
	// so a line must mean the state change really happened.
	logEvent("job_failed", map[string]interface{}{
		"job_id":    job.ID,
		"worker_id": req.WorkerID,
		"lease_id":  req.LeaseID,
		"attempts":  job.Attempts,
	})

	if job.State == models.StateDead {
		logEvent("job_dead", map[string]interface{}{
			"job_id":   job.ID,
			"attempts": job.Attempts,
		})
	} else {
		logEvent("job_retry_scheduled", map[string]interface{}{
			"job_id":            job.ID,
			"attempts":          job.Attempts,
			"next_available_at": job.NextAvailableAt,
		})
	}

	w.WriteHeader(http.StatusOK)

}

func (s *Server) handleJobs(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	rows, err := s.db.Query(`
        SELECT id, payload, state, attempts, max_tries, lease_id, 
                COALESCE(lease_owner, ''), COALESCE(lease_expires_at, 0), COALESCE(next_available_at, 0)
            FROM Jobs`)
	if err != nil {
		log.Println("Failed to query: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	defer rows.Close()

	jobs := make(map[string]*models.Job)

	for rows.Next() {
		var job models.Job

		err = rows.Scan(&job.ID, &job.Payload, &job.State, &job.Attempts, &job.MaxTries, &job.LeaseID, &job.LeaseOwner, &job.LeaseExpiresAt, &job.NextAvailableAt)
		if err != nil {
			log.Println("Failed to Scan: ", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}

		jobs[job.ID] = &job

	}

	if err = rows.Err(); err != nil {
		log.Println("Error in row iteration: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(jobs)
}

func (s *Server) handleDead(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}

	rows, err := s.db.Query(`
            SELECT id, payload, state, attempts, max_tries, lease_id, 
                COALESCE(lease_owner, ''), COALESCE(lease_expires_at, 0), COALESCE(next_available_at, 0)
            FROM Jobs
            WHERE state = $1
        `, models.StateDead)
	if err != nil {
		log.Println("Failed to query: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	defer rows.Close()

	dead := make(map[string]*models.Job)

	for rows.Next() {
		var job models.Job

		err = rows.Scan(&job.ID, &job.Payload, &job.State, &job.Attempts, &job.MaxTries, &job.LeaseID, &job.LeaseOwner, &job.LeaseExpiresAt, &job.NextAvailableAt)
		if err != nil {
			log.Println("Failed to Scan: ", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}

		dead[job.ID] = &job

	}

	if err = rows.Err(); err != nil {
		log.Println("Error in row iteration: ", err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(dead)
}

func (s *Server) Sweep() []uuid.UUID {
	now := time.Now().Unix()

	var expiredIDs []uuid.UUID = make([]uuid.UUID, 0)

	tx, err := s.db.Begin()
	if err != nil {
		log.Println("Error with db.DB.Begin(): ", err)
		return expiredIDs
	}
	defer tx.Rollback()

	// An expired lease is an attempt: otherwise a job that crashes its worker would be
	// handed out forever and never reach DEAD.
	rows, err := tx.Query(`
		UPDATE Jobs 
		SET attempts = attempts + 1,
			state = CASE WHEN attempts + 1 >= max_tries THEN 'DEAD'::job_state ELSE 'QUEUED'::job_state END,
			lease_owner=NULL, lease_expires_at=0, next_available_at=0 
		WHERE id IN (
			SELECT id from Jobs WHERE state = 'LEASED' AND lease_expires_at <= $1 
			FOR UPDATE SKIP LOCKED
		) RETURNING id, state, attempts`, now)
	if err != nil {
		log.Println("Error with tx.Query(): ", err)
		return expiredIDs
	}
	defer rows.Close()

	dead := make(map[uuid.UUID]int) // job id -> attempts used
	for rows.Next() {
		var id uuid.UUID
		var state models.JobState
		var attempts int
		err = rows.Scan(&id, &state, &attempts)
		if err != nil {
			log.Println("Error with rows.Scan(): ", err)
			return expiredIDs
		}
		expiredIDs = append(expiredIDs, id)
		if state == models.StateDead {
			dead[id] = attempts
		}
	}
	if err = rows.Err(); err != nil {
		log.Println("Error with iteration: ", err)
		return expiredIDs
	}

	if err = tx.Commit(); err != nil {
		log.Println("Error committing lease expiration tx:", err)
		return expiredIDs
	}

	for _, id := range expiredIDs {
		logEvent("lease_expired", map[string]interface{}{
			"job_id": id,
		})
		if attempts, ok := dead[id]; ok {
			logEvent("job_dead", map[string]interface{}{
				"job_id":   id,
				"attempts": attempts,
			})
		}
	}

	if requeued := len(expiredIDs) - len(dead); requeued > 0 {
		s.notify(requeued)
	}

	return expiredIDs
}

// exponential back off and jitter
func retryDelaySeconds(attempts int) int64 {
	if attempts < 1 {
		attempts = 1
	}
	const base int64 = 5
	const capDelay int64 = 30

	delay := base << int64(attempts-1)
	if delay > capDelay {
		delay = capDelay
	}

	return rand.Int63n(delay + 1) //random delay between 0 and delay
}

// requireAuth wraps a handler so it only runs if the request carries the
// correct "Authorization: Bearer <token>" header. subtle.ConstantTimeCompare
// (not ==) matters here specifically because == short-circuits on the first
// mismatched byte — over many requests that timing difference leaks how many
// leading bytes of a guess were correct. ConstantTimeCompare always checks
// every byte, so the comparison itself reveals nothing.
func requireAuth(token string, next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		const prefix = "Bearer "

		header := r.Header.Get("Authorization")
		if !strings.HasPrefix(header, prefix) {
			w.Header().Set("WWW-Authenticate", "Bearer")
			w.WriteHeader(http.StatusUnauthorized)
			return
		}

		provided := strings.TrimPrefix(header, prefix)
		if subtle.ConstantTimeCompare([]byte(provided), []byte(token)) != 1 {
			w.Header().Set("WWW-Authenticate", "Bearer")
			w.WriteHeader(http.StatusUnauthorized)
			return
		}

		next(w, r)
	}
}

// logEvent writes "event=<name>, k=v k=v ...". The comma after the event name is
// written unconditionally: the CloudWatch metric filters in infra/modules/compute
// match on "event=<name>," so the comma is what stops job_failed from also matching
// job_failed_permanently. Don't make it depend on whether fields exist.
func logEvent(event string, fields map[string]any) {
	msg := fmt.Sprintf("event=%s,", event)
	for k, v := range fields {
		msg += fmt.Sprintf(" %s=%v", k, v)
	}
	log.Println(msg)
}

func init() {
	prometheus.MustRegister(jobsEnqueuedMetric)
	prometheus.MustRegister(jobsAckedMetric)
	prometheus.MustRegister(jobsFailedMetric)
}

func main() {
	authToken := os.Getenv("AUTH_TOKEN")
	if authToken == "" {
		// Fail closed: refuse to boot rather than silently serving every
		// protected route unauthenticated because the env var was forgotten.
		log.Fatal("AUTH_TOKEN must be set")
	}

	db.InitDB()
	srv := NewServer(db.DB)

	// /health and /metrics stay open — both are only ever hit from a
	// trusted context (LB/monitoring health checks, and Prometheus, which
	// in this project only ever scrapes the local docker-compose broker,
	// never the deployed public IP), and gating them buys little beyond
	// one more place the token has to be threaded through.
	http.HandleFunc("/health", srv.handleHealth)

	http.Handle("/metrics", promhttp.Handler())

	http.HandleFunc("/enqueue", requireAuth(authToken, srv.handleEnqueue))

	http.HandleFunc("/poll", requireAuth(authToken, srv.handlePoll))

	http.HandleFunc("/ack", requireAuth(authToken, srv.handleAck))

	http.HandleFunc("/fail", requireAuth(authToken, srv.handleFail))

	http.HandleFunc("/jobs", requireAuth(authToken, srv.handleJobs))

	http.HandleFunc("/dead", requireAuth(authToken, srv.handleDead))

	// --- BACKGROUND PROCESSES ---

	go func() {
		ticker := time.NewTicker(1 * time.Second)
		defer ticker.Stop()

		for range ticker.C {
			srv.Sweep()
		}
	}()

	// --- GRACEFUL SHUTDOWN SERVER LOGIC ---

	server := &http.Server{
		Addr:    ":8080",
		Handler: nil,
	}
	// Without this, idle long polls outlast the shutdown deadline below.
	server.RegisterOnShutdown(srv.Stop)

	go func() {
		log.Println("Listening on port 8080")

		err := server.ListenAndServe()
		if err != nil && err != http.ErrServerClosed {
			log.Fatal("Server Crashed: ", err)
		}
	}()

	quit := make(chan os.Signal, 1)

	signal.Notify(quit, os.Interrupt, syscall.SIGTERM)

	<-quit

	log.Println("Interrupt signal received. Initiating graceful shutdown...")

	ctx, cancel := context.WithTimeout(context.Background(), time.Second*5)
	defer cancel()

	if err := server.Shutdown(ctx); err != nil {
		log.Fatalf("Server forced to shutdown: %v", err)
	}

	log.Println("Closing database connections...")
	if err := db.DB.Close(); err != nil {
		log.Fatalf("Database connection close failed: %v", err)
	}

	log.Println("Graceful shutdown complete.")
}

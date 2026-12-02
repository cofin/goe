-- SPDX-FileCopyrightText: 2026 The GOE Authors
-- SPDX-License-Identifier: Apache-2.0

-- name: oracle_probe_tables
SELECT COUNT(*) AS cnt
FROM ALL_TABLES
WHERE OWNER = UPPER(:repo_user)
  AND TABLE_NAME IN ('GOE_QUEUE_JOBS', 'GOE_QUEUE_LEASES', 'GOE_QUEUE_UNIQUE_KEYS');

-- name: oracle_ddl_jobs_table
CREATE TABLE /* slot: repo_user */.GOE_QUEUE_JOBS (
    JOB_ID           VARCHAR2(64)                     NOT NULL,
    EXECUTION_ID     VARCHAR2(64)                     NOT NULL,
    QUEUE            VARCHAR2(128) DEFAULT 'default'  NOT NULL,
    TASK_NAME        VARCHAR2(256)                    NOT NULL,
    TABLE_KEY        VARCHAR2(260),
    PAYLOAD          BLOB                             NOT NULL,
    ATTEMPT          NUMBER(10)    DEFAULT 0          NOT NULL,
    MAX_ATTEMPTS     NUMBER(10)    DEFAULT 3          NOT NULL,
    STATUS           VARCHAR2(32)  DEFAULT 'ready'    NOT NULL,
    SCHEDULED_AT_MS  NUMBER(19),
    LEASE_UNTIL_MS   NUMBER(19)    DEFAULT 0          NOT NULL,
    WORKER_ID        VARCHAR2(128),
    HEADERS          CLOB,
    LAST_ERROR       CLOB,
    PRIORITY         NUMBER(10)    DEFAULT 0          NOT NULL,
    EXPIRES_AT_MS    NUMBER(19),
    COMPLETED_AT_MS  NUMBER(19),
    HEARTBEAT_AT_MS  NUMBER(19),
    RESULT           BLOB,
    ERROR            CLOB,
    CANCEL_REQUESTED NUMBER(1)     DEFAULT 0          NOT NULL,
    CREATED_AT_MS    NUMBER(19)                       NOT NULL,
    UPDATED_AT_MS    NUMBER(19)                       NOT NULL,
    CONSTRAINT GOE_QUEUE_JOBS_PK PRIMARY KEY (JOB_ID),
    CONSTRAINT GOE_QUEUE_JOBS_EXEC_UQ UNIQUE (EXECUTION_ID)
);

-- name: oracle_ddl_jobs_claim_ix
CREATE INDEX /* slot: repo_user */.GOE_QUEUE_JOBS_CLAIM_IX
ON /* slot: repo_user */.GOE_QUEUE_JOBS (QUEUE, STATUS, SCHEDULED_AT_MS, LEASE_UNTIL_MS);

-- name: oracle_ddl_jobs_stale_ix
CREATE INDEX /* slot: repo_user */.GOE_QUEUE_JOBS_STALE_IX
ON /* slot: repo_user */.GOE_QUEUE_JOBS (STATUS, LEASE_UNTIL_MS);

-- name: oracle_ddl_jobs_terminal_ix
CREATE INDEX /* slot: repo_user */.GOE_QUEUE_JOBS_TERMINAL_IX
ON /* slot: repo_user */.GOE_QUEUE_JOBS (STATUS, COMPLETED_AT_MS);

-- name: oracle_ddl_jobs_created_ix
CREATE INDEX /* slot: repo_user */.GOE_QUEUE_JOBS_CREATED_IX
ON /* slot: repo_user */.GOE_QUEUE_JOBS (STATUS, CREATED_AT_MS);

-- name: oracle_ddl_leases_table
CREATE TABLE /* slot: repo_user */.GOE_QUEUE_LEASES (
    LEASE_KEY     VARCHAR2(256) NOT NULL,
    OWNER_ID      VARCHAR2(128) NOT NULL,
    EXPIRES_AT_MS NUMBER(19)    NOT NULL,
    CONSTRAINT GOE_QUEUE_LEASES_PK PRIMARY KEY (LEASE_KEY)
);

-- name: oracle_ddl_unique_keys_table
CREATE TABLE /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS (
    UNIQUE_KEY    VARCHAR2(260) NOT NULL,
    EXPIRES_AT_MS NUMBER(19),
    JOB_ID        VARCHAR2(64),
    TASK_NAME     VARCHAR2(256),
    CREATED_AT_MS NUMBER(19),
    CONSTRAINT GOE_QUEUE_UNIQUE_KEYS_PK PRIMARY KEY (UNIQUE_KEY)
);

-- name: oracle_ddl_endpoints_table
CREATE TABLE /* slot: repo_user */.GOE_LISTENER_ENDPOINTS (
    ENDPOINT_ID       VARCHAR2(128)            NOT NULL,
    LISTENER_GROUP_ID VARCHAR2(128)            NOT NULL,
    HOST_URL          VARCHAR2(512)            NOT NULL,
    WORKER_ROLE       VARCHAR2(32)             NOT NULL,
    VERSION           VARCHAR2(64)             NOT NULL,
    UPDATED_AT        TIMESTAMP WITH TIME ZONE NOT NULL,
    EXPIRES_AT        TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT GOE_LISTENER_ENDPOINTS_PK PRIMARY KEY (ENDPOINT_ID)
);

-- name: oracle_insert_job
INSERT INTO /* slot: repo_user */.GOE_QUEUE_JOBS (
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
) VALUES (
    :job_id,
    :execution_id,
    :queue,
    :task_name,
    :table_key,
    :payload,
    :attempt,
    :max_attempts,
    :status,
    :scheduled_at_ms,
    :lease_until_ms,
    :worker_id,
    :headers,
    :last_error,
    :priority,
    :expires_at_ms,
    :completed_at_ms,
    :heartbeat_at_ms,
    :result,
    :error,
    :cancel_requested,
    :created_at_ms,
    :updated_at_ms
);

-- name: oracle_claim_ready_jobs
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE STATUS = 'ready'
  AND CANCEL_REQUESTED = 0
  AND (SCHEDULED_AT_MS IS NULL OR SCHEDULED_AT_MS <= :now_ms)
ORDER BY PRIORITY DESC, CREATED_AT_MS ASC
FOR UPDATE SKIP LOCKED;

-- name: oracle_mark_claimed
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'claimed',
    ATTEMPT         = :next_attempt,
    WORKER_ID       = :worker_id,
    LEASE_UNTIL_MS  = :lease_until_ms,
    HEARTBEAT_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND (
      STATUS = 'ready'
      OR (STATUS = 'claimed' AND LEASE_UNTIL_MS > 0 AND LEASE_UNTIL_MS <= :now_ms)
  );

-- name: oracle_mark_running
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET LEASE_UNTIL_MS  = :lease_until_ms,
    HEARTBEAT_AT_MS = COALESCE(HEARTBEAT_AT_MS, :now_ms),
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND WORKER_ID = :worker_id
  AND STATUS = 'claimed';

-- name: oracle_renew_lease
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET LEASE_UNTIL_MS  = :lease_until_ms,
    HEARTBEAT_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND WORKER_ID = :worker_id
  AND STATUS = 'claimed'
RETURNING CANCEL_REQUESTED INTO :out_cancel_requested;

-- name: oracle_release_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'ready',
    WORKER_ID       = NULL,
    LEASE_UNTIL_MS  = 0,
    HEARTBEAT_AT_MS = NULL,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND (:worker_id IS NULL OR WORKER_ID = :worker_id)
  AND STATUS = 'claimed';

-- name: oracle_ack_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'completed',
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND ATTEMPT = :attempt
  AND (:worker_id IS NULL OR WORKER_ID = :worker_id)
  AND STATUS = 'claimed';

-- name: oracle_nack_retry_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'ready',
    ATTEMPT         = ATTEMPT + 1,
    SCHEDULED_AT_MS = :retry_sched_ms,
    ERROR           = :error,
    LAST_ERROR      = :error,
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND ATTEMPT = :attempt
  AND (:worker_id IS NULL OR WORKER_ID = :worker_id)
  AND STATUS = 'claimed';

-- name: oracle_nack_dead_letter_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'dead_letter',
    ERROR           = :error,
    LAST_ERROR      = :error,
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID = :job_id
  AND ATTEMPT = :attempt
  AND (:worker_id IS NULL OR WORKER_ID = :worker_id)
  AND STATUS = 'claimed';

-- name: oracle_mark_terminal
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = :status,
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :completed_at_ms,
    ERROR           = :error_message,
    LAST_ERROR      = :error_message,
    UPDATED_AT_MS   = :updated_at_ms
WHERE JOB_ID = :job_id
  AND WORKER_ID = :worker_id
  AND STATUS = 'claimed';

-- name: oracle_cancel_ready_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS           = 'cancelled',
    CANCEL_REQUESTED = 1,
    LEASE_UNTIL_MS   = 0,
    WORKER_ID        = NULL,
    COMPLETED_AT_MS  = :now_ms,
    ERROR            = COALESCE(:error_message, ERROR, TO_CLOB('Cancelled by operator')),
    LAST_ERROR       = COALESCE(:error_message, LAST_ERROR, TO_CLOB('Cancelled by operator')),
    UPDATED_AT_MS    = :now_ms
WHERE EXECUTION_ID = :execution_id
  AND STATUS = 'ready';

-- name: oracle_request_cancel_claimed_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET CANCEL_REQUESTED = 1,
    ERROR            = COALESCE(:error_message, ERROR),
    LAST_ERROR       = COALESCE(:error_message, LAST_ERROR),
    UPDATED_AT_MS    = :now_ms
WHERE EXECUTION_ID = :execution_id
  AND STATUS = 'claimed';

-- name: oracle_mark_cancelled
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS           = 'cancelled',
    CANCEL_REQUESTED = 1,
    LEASE_UNTIL_MS   = 0,
    WORKER_ID        = NULL,
    COMPLETED_AT_MS  = :completed_at_ms,
    ERROR            = COALESCE(:error_message, ERROR, TO_CLOB('Cancelled by operator')),
    LAST_ERROR       = COALESCE(:error_message, LAST_ERROR, TO_CLOB('Cancelled by operator')),
    UPDATED_AT_MS    = :updated_at_ms
WHERE JOB_ID = :job_id
  AND WORKER_ID = :worker_id
  AND STATUS = 'claimed';

-- name: oracle_cancel_by_job_id
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS           = 'cancelled',
    CANCEL_REQUESTED = 1,
    LEASE_UNTIL_MS   = 0,
    WORKER_ID        = NULL,
    COMPLETED_AT_MS  = :now_ms,
    UPDATED_AT_MS    = :now_ms
WHERE JOB_ID = :job_id
  AND STATUS IN ('ready', 'claimed');

-- name: oracle_interrupt_job
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS           = 'cancelled',
    CANCEL_REQUESTED = 1,
    LEASE_UNTIL_MS   = 0,
    WORKER_ID        = NULL,
    COMPLETED_AT_MS  = :now_ms,
    ERROR            = COALESCE(:error_message, ERROR),
    LAST_ERROR       = COALESCE(:error_message, LAST_ERROR),
    UPDATED_AT_MS    = :now_ms
WHERE JOB_ID = :job_id
  AND STATUS IN ('ready', 'claimed');

-- name: oracle_reap_expired_to_cancelled
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'cancelled',
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    ERROR           = COALESCE(ERROR, TO_CLOB('Job cancelled after lease expiration')),
    LAST_ERROR      = COALESCE(LAST_ERROR, TO_CLOB('Job cancelled after lease expiration')),
    UPDATED_AT_MS   = :now_ms
WHERE STATUS = 'claimed'
  AND CANCEL_REQUESTED = 1
  AND LEASE_UNTIL_MS > 0
  AND LEASE_UNTIL_MS <= :now_ms;

-- name: oracle_reap_expired_to_ready
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'ready',
    ATTEMPT         = ATTEMPT + 1,
    WORKER_ID       = NULL,
    LEASE_UNTIL_MS  = 0,
    HEARTBEAT_AT_MS = NULL,
    UPDATED_AT_MS   = :now_ms
WHERE STATUS = 'claimed'
  AND CANCEL_REQUESTED = 0
  AND LEASE_UNTIL_MS > 0
  AND LEASE_UNTIL_MS <= :now_ms
  AND ATTEMPT < MAX_ATTEMPTS;

-- name: oracle_reap_expired_to_dead_letter
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'dead_letter',
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    ERROR           = COALESCE(ERROR, TO_CLOB('Job lease expired and max_attempts exhausted')),
    LAST_ERROR      = COALESCE(LAST_ERROR, TO_CLOB('Job lease expired and max_attempts exhausted')),
    UPDATED_AT_MS   = :now_ms
WHERE STATUS = 'claimed'
  AND CANCEL_REQUESTED = 0
  AND LEASE_UNTIL_MS > 0
  AND LEASE_UNTIL_MS <= :now_ms
  AND ATTEMPT >= MAX_ATTEMPTS;

-- name: oracle_cleanup_terminal_unique_keys
DELETE FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE JOB_ID IN (
    SELECT JOB_ID
    FROM /* slot: repo_user */.GOE_QUEUE_JOBS
    WHERE STATUS IN ('completed', 'failed', 'cancelled', 'dead_letter', 'expired')
);

-- name: oracle_promote_scheduled
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET SCHEDULED_AT_MS = NULL,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID IN (
    SELECT JOB_ID
    FROM /* slot: repo_user */.GOE_QUEUE_JOBS
    WHERE STATUS = 'ready'
      AND SCHEDULED_AT_MS IS NOT NULL
      AND SCHEDULED_AT_MS <= :now_ms
    FETCH FIRST :limit ROWS ONLY
);

-- name: oracle_get_job_by_execution_id
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE EXECUTION_ID = :execution_id;

-- name: oracle_get_job_by_id
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE JOB_ID = :job_id;

-- name: oracle_get_active_job_for_table
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE TABLE_KEY = :table_key
  AND STATUS IN ('ready', 'claimed');

-- name: oracle_get_entry_by_key
SELECT
    j.JOB_ID,
    j.EXECUTION_ID,
    j.QUEUE,
    j.TASK_NAME,
    j.TABLE_KEY,
    j.PAYLOAD,
    j.ATTEMPT,
    j.MAX_ATTEMPTS,
    j.STATUS,
    j.SCHEDULED_AT_MS,
    j.LEASE_UNTIL_MS,
    j.WORKER_ID,
    j.HEADERS,
    j.LAST_ERROR,
    j.PRIORITY,
    j.EXPIRES_AT_MS,
    j.COMPLETED_AT_MS,
    j.HEARTBEAT_AT_MS,
    j.RESULT,
    j.ERROR,
    j.CANCEL_REQUESTED,
    j.CREATED_AT_MS,
    j.UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS j
LEFT JOIN /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS u
  ON u.JOB_ID = j.JOB_ID
WHERE (
    u.UNIQUE_KEY = :unique_key
    OR j.TABLE_KEY = :unique_key
    OR JSON_VALUE(j.HEADERS, '$.key') = :unique_key
    OR JSON_VALUE(j.HEADERS, '$.idempotency_key') = :unique_key
)
  AND (:queue IS NULL OR j.QUEUE = :queue)
ORDER BY j.CREATED_AT_MS DESC
FETCH FIRST 1 ROWS ONLY;

-- name: oracle_list_jobs
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE (:status IS NULL OR STATUS = :status)
ORDER BY CREATED_AT_MS DESC
FETCH FIRST :limit ROWS ONLY;

-- name: oracle_list_entries
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE (:queue IS NULL OR QUEUE = :queue)
  AND (:status IS NULL OR STATUS = :status)
ORDER BY CREATED_AT_MS ASC
FETCH FIRST :limit ROWS ONLY;

-- name: oracle_purge_terminal_jobs
DELETE FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE STATUS IN ('completed', 'failed', 'cancelled', 'dead_letter', 'expired')
  AND (
      COALESCE(COMPLETED_AT_MS, UPDATED_AT_MS) <= :before_ms
      OR (EXPIRES_AT_MS IS NOT NULL AND EXPIRES_AT_MS <= :before_ms)
  );

-- name: oracle_purge_terminal_jobs_limited
DELETE FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE JOB_ID IN (
    SELECT JOB_ID
    FROM /* slot: repo_user */.GOE_QUEUE_JOBS
    WHERE STATUS IN ('completed', 'failed', 'cancelled', 'dead_letter', 'expired')
      AND (
          COALESCE(COMPLETED_AT_MS, UPDATED_AT_MS) <= :before_ms
          OR (EXPIRES_AT_MS IS NOT NULL AND EXPIRES_AT_MS <= :before_ms)
      )
    ORDER BY COALESCE(COMPLETED_AT_MS, UPDATED_AT_MS) ASC
    FETCH FIRST :limit ROWS ONLY
);

-- name: oracle_expire_overdue
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'expired',
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE STATUS IN ('ready', 'claimed')
  AND EXPIRES_AT_MS IS NOT NULL
  AND EXPIRES_AT_MS <= :now_ms;

-- name: oracle_expire_overdue_limited
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET STATUS          = 'expired',
    LEASE_UNTIL_MS  = 0,
    WORKER_ID       = NULL,
    COMPLETED_AT_MS = :now_ms,
    UPDATED_AT_MS   = :now_ms
WHERE JOB_ID IN (
    SELECT JOB_ID
    FROM /* slot: repo_user */.GOE_QUEUE_JOBS
    WHERE STATUS IN ('ready', 'claimed')
      AND EXPIRES_AT_MS IS NOT NULL
      AND EXPIRES_AT_MS <= :now_ms
    ORDER BY EXPIRES_AT_MS ASC
    FETCH FIRST :limit ROWS ONLY
);

-- name: oracle_assign_worker
UPDATE /* slot: repo_user */.GOE_QUEUE_JOBS
SET WORKER_ID     = :worker_id,
    UPDATED_AT_MS = :now_ms
WHERE JOB_ID = :job_id
  AND ATTEMPT = :attempt
  AND STATUS = 'claimed';

-- name: oracle_pop_dead_letter_select
SELECT
    JOB_ID,
    EXECUTION_ID,
    QUEUE,
    TASK_NAME,
    TABLE_KEY,
    PAYLOAD,
    ATTEMPT,
    MAX_ATTEMPTS,
    STATUS,
    SCHEDULED_AT_MS,
    LEASE_UNTIL_MS,
    WORKER_ID,
    HEADERS,
    LAST_ERROR,
    PRIORITY,
    EXPIRES_AT_MS,
    COMPLETED_AT_MS,
    HEARTBEAT_AT_MS,
    RESULT,
    ERROR,
    CANCEL_REQUESTED,
    CREATED_AT_MS,
    UPDATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE JOB_ID = :job_id
  AND STATUS = 'dead_letter'
FOR UPDATE;

-- name: oracle_delete_dead_letter
DELETE FROM /* slot: repo_user */.GOE_QUEUE_JOBS
WHERE JOB_ID = :job_id
  AND STATUS = 'dead_letter';

-- name: oracle_reserve_identity
MERGE INTO /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS dst
USING (
    SELECT
        :unique_key    AS UNIQUE_KEY,
        :job_id        AS JOB_ID,
        :task_name     AS TASK_NAME,
        :expires_at_ms AS EXPIRES_AT_MS,
        :created_at_ms AS CREATED_AT_MS
    FROM DUAL
) src
ON (dst.UNIQUE_KEY = src.UNIQUE_KEY)
WHEN MATCHED THEN
    UPDATE SET
        dst.JOB_ID        = src.JOB_ID,
        dst.TASK_NAME     = src.TASK_NAME,
        dst.EXPIRES_AT_MS = src.EXPIRES_AT_MS,
        dst.CREATED_AT_MS = src.CREATED_AT_MS
    WHERE dst.EXPIRES_AT_MS IS NOT NULL
      AND dst.EXPIRES_AT_MS <= :now_ms
WHEN NOT MATCHED THEN
    INSERT (
        UNIQUE_KEY,
        EXPIRES_AT_MS,
        JOB_ID,
        TASK_NAME,
        CREATED_AT_MS
    ) VALUES (
        src.UNIQUE_KEY,
        src.EXPIRES_AT_MS,
        src.JOB_ID,
        src.TASK_NAME,
        src.CREATED_AT_MS
    );

-- name: oracle_get_reservation
SELECT
    UNIQUE_KEY,
    JOB_ID,
    TASK_NAME,
    CREATED_AT_MS
FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE UNIQUE_KEY = :unique_key
  AND (EXPIRES_AT_MS IS NULL OR EXPIRES_AT_MS > :now_ms);

-- name: oracle_lookup_active_execution_for_unique_key
SELECT j.EXECUTION_ID
FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS u
LEFT JOIN /* slot: repo_user */.GOE_QUEUE_JOBS j
  ON j.JOB_ID = u.JOB_ID
WHERE u.UNIQUE_KEY = :unique_key
  AND (u.EXPIRES_AT_MS IS NULL OR u.EXPIRES_AT_MS > :now_ms);

-- name: oracle_reset_identity
DELETE FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE UNIQUE_KEY = :unique_key;

-- name: oracle_reset_identity_fenced
DELETE FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE UNIQUE_KEY = :unique_key
  AND JOB_ID = :expected_job_id;

-- name: oracle_delete_unique_keys_for_job
DELETE FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE JOB_ID = :job_id;

-- name: oracle_purge_expired_unique_keys
DELETE FROM /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS
WHERE EXPIRES_AT_MS IS NOT NULL
  AND EXPIRES_AT_MS <= :before_ms;

-- name: oracle_reserve_unique_key
MERGE INTO /* slot: repo_user */.GOE_QUEUE_UNIQUE_KEYS dst
USING (
    SELECT
        :unique_key    AS UNIQUE_KEY,
        :expires_at_ms AS EXPIRES_AT_MS
    FROM DUAL
) src
ON (dst.UNIQUE_KEY = src.UNIQUE_KEY)
WHEN MATCHED THEN
    UPDATE SET dst.EXPIRES_AT_MS = src.EXPIRES_AT_MS
    WHERE dst.EXPIRES_AT_MS IS NOT NULL
      AND dst.EXPIRES_AT_MS <= :now_ms
WHEN NOT MATCHED THEN
    INSERT (UNIQUE_KEY, EXPIRES_AT_MS)
    VALUES (src.UNIQUE_KEY, src.EXPIRES_AT_MS);

-- name: oracle_acquire_lease
MERGE INTO /* slot: repo_user */.GOE_QUEUE_LEASES dst
USING (
    SELECT
        :lease_key     AS LEASE_KEY,
        :owner_id      AS OWNER_ID,
        :expires_at_ms AS EXPIRES_AT_MS
    FROM DUAL
) src
ON (dst.LEASE_KEY = src.LEASE_KEY)
WHEN MATCHED THEN
    UPDATE SET
        dst.OWNER_ID      = src.OWNER_ID,
        dst.EXPIRES_AT_MS = src.EXPIRES_AT_MS
    WHERE dst.EXPIRES_AT_MS <= :now_ms
       OR dst.OWNER_ID = src.OWNER_ID
WHEN NOT MATCHED THEN
    INSERT (LEASE_KEY, OWNER_ID, EXPIRES_AT_MS)
    VALUES (src.LEASE_KEY, src.OWNER_ID, src.EXPIRES_AT_MS);

-- name: oracle_release_lease
DELETE FROM /* slot: repo_user */.GOE_QUEUE_LEASES
WHERE LEASE_KEY = :lease_key
  AND OWNER_ID = :owner_id;

-- name: oracle_upsert_heartbeat
MERGE INTO /* slot: repo_user */.GOE_LISTENER_ENDPOINTS dst
USING (
    SELECT
        :endpoint_id       AS ENDPOINT_ID,
        :listener_group_id AS LISTENER_GROUP_ID,
        :host_url          AS HOST_URL,
        :worker_role       AS WORKER_ROLE,
        :version           AS VERSION,
        :updated_at        AS UPDATED_AT,
        :expires_at        AS EXPIRES_AT
    FROM DUAL
) src
ON (dst.ENDPOINT_ID = src.ENDPOINT_ID)
WHEN MATCHED THEN
    UPDATE SET
        dst.LISTENER_GROUP_ID = src.LISTENER_GROUP_ID,
        dst.HOST_URL          = src.HOST_URL,
        dst.WORKER_ROLE       = src.WORKER_ROLE,
        dst.VERSION           = src.VERSION,
        dst.UPDATED_AT        = src.UPDATED_AT,
        dst.EXPIRES_AT        = src.EXPIRES_AT
WHEN NOT MATCHED THEN
    INSERT (
        ENDPOINT_ID,
        LISTENER_GROUP_ID,
        HOST_URL,
        WORKER_ROLE,
        VERSION,
        UPDATED_AT,
        EXPIRES_AT
    ) VALUES (
        src.ENDPOINT_ID,
        src.LISTENER_GROUP_ID,
        src.HOST_URL,
        src.WORKER_ROLE,
        src.VERSION,
        src.UPDATED_AT,
        src.EXPIRES_AT
    );

-- name: oracle_list_active_heartbeats
SELECT
    ENDPOINT_ID,
    LISTENER_GROUP_ID,
    HOST_URL,
    WORKER_ROLE,
    UPDATED_AT,
    EXPIRES_AT,
    VERSION
FROM /* slot: repo_user */.GOE_LISTENER_ENDPOINTS
WHERE EXPIRES_AT > :now
ORDER BY ENDPOINT_ID ASC;

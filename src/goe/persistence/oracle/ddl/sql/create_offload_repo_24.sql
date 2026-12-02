-- SPDX-FileCopyrightText: 2026 The GOE Authors
-- SPDX-License-Identifier: Apache-2.0

define goe_offload_repo_version = '2.4'
define goe_offload_repo_comments = "GOE Listener durable job queue and node endpoints for &goe_offload_repo_version."
define REPO_USER = &goe_db_repo_user

PROMPT Installing GOE repository &goe_offload_repo_version....

-- GOE_QUEUE_JOBS
-- -----------------------------------------------------------------------------------------------
CREATE TABLE &REPO_USER..GOE_QUEUE_JOBS (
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
) TABLESPACE "&goe_repo_tablespace";

CREATE INDEX &REPO_USER..GOE_QUEUE_JOBS_CLAIM_IX
    ON &REPO_USER..GOE_QUEUE_JOBS (QUEUE, STATUS, SCHEDULED_AT_MS, LEASE_UNTIL_MS)
    TABLESPACE "&goe_repo_tablespace";

CREATE INDEX &REPO_USER..GOE_QUEUE_JOBS_STALE_IX
    ON &REPO_USER..GOE_QUEUE_JOBS (STATUS, LEASE_UNTIL_MS)
    TABLESPACE "&goe_repo_tablespace";

CREATE INDEX &REPO_USER..GOE_QUEUE_JOBS_TERMINAL_IX
    ON &REPO_USER..GOE_QUEUE_JOBS (STATUS, COMPLETED_AT_MS)
    TABLESPACE "&goe_repo_tablespace";

CREATE INDEX &REPO_USER..GOE_QUEUE_JOBS_CREATED_IX
    ON &REPO_USER..GOE_QUEUE_JOBS (STATUS, CREATED_AT_MS)
    TABLESPACE "&goe_repo_tablespace";

-- GOE_QUEUE_LEASES
-- -----------------------------------------------------------------------------------------------
CREATE TABLE &REPO_USER..GOE_QUEUE_LEASES (
    LEASE_KEY     VARCHAR2(256) NOT NULL,
    OWNER_ID      VARCHAR2(128) NOT NULL,
    EXPIRES_AT_MS NUMBER(19)    NOT NULL,
    CONSTRAINT GOE_QUEUE_LEASES_PK PRIMARY KEY (LEASE_KEY)
) TABLESPACE "&goe_repo_tablespace";

-- GOE_QUEUE_UNIQUE_KEYS
-- -----------------------------------------------------------------------------------------------
CREATE TABLE &REPO_USER..GOE_QUEUE_UNIQUE_KEYS (
    UNIQUE_KEY    VARCHAR2(260) NOT NULL,
    EXPIRES_AT_MS NUMBER(19),
    JOB_ID        VARCHAR2(64),
    TASK_NAME     VARCHAR2(256),
    CREATED_AT_MS NUMBER(19),
    CONSTRAINT GOE_QUEUE_UNIQUE_KEYS_PK PRIMARY KEY (UNIQUE_KEY)
) TABLESPACE "&goe_repo_tablespace";

-- GOE_LISTENER_ENDPOINTS
-- -----------------------------------------------------------------------------------------------
CREATE TABLE &REPO_USER..GOE_LISTENER_ENDPOINTS (
    ENDPOINT_ID       VARCHAR2(128)            NOT NULL,
    LISTENER_GROUP_ID VARCHAR2(128)            NOT NULL,
    HOST_URL          VARCHAR2(512)            NOT NULL,
    WORKER_ROLE       VARCHAR2(32)             NOT NULL,
    VERSION           VARCHAR2(64)             NOT NULL,
    UPDATED_AT        TIMESTAMP WITH TIME ZONE NOT NULL,
    EXPIRES_AT        TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT GOE_LISTENER_ENDPOINTS_PK PRIMARY KEY (ENDPOINT_ID)
) TABLESPACE "&goe_repo_tablespace";

GRANT SELECT, INSERT, UPDATE, DELETE ON &REPO_USER..GOE_QUEUE_JOBS TO &goe_db_adm_user;
GRANT SELECT, INSERT, UPDATE, DELETE ON &REPO_USER..GOE_QUEUE_LEASES TO &goe_db_adm_user;
GRANT SELECT, INSERT, UPDATE, DELETE ON &REPO_USER..GOE_QUEUE_UNIQUE_KEYS TO &goe_db_adm_user;
GRANT SELECT, INSERT, UPDATE, DELETE ON &REPO_USER..GOE_LISTENER_ENDPOINTS TO &goe_db_adm_user;

--------------------------------------------------------------------------------------------------
@@upgrade_offload_repo_version.sql

PROMPT GOE repository &goe_offload_repo_version. installed.

undefine REPO_USER
undefine goe_offload_repo_version
undefine goe_offload_repo_comments

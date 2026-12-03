CREATE DATABASE IF NOT EXISTS securevote
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

USE securevote;

CREATE TABLE IF NOT EXISTS voters (
    voter_id        VARCHAR(64) PRIMARY KEY,
    name            VARCHAR(255) NOT NULL,
    email           VARCHAR(255),
    mobile          VARCHAR(20) NULL,
    has_twin        TINYINT(1) NOT NULL DEFAULT 0,
    contact_verified TINYINT(1) NOT NULL DEFAULT 0,
    constituency    VARCHAR(255) NOT NULL DEFAULT '',
    face_encoding   BLOB NOT NULL,
    photo_base64    MEDIUMTEXT NULL,
    has_voted       TINYINT(1) NOT NULL DEFAULT 0,
    voted_at        DATETIME NULL,
    registered_at   DATETIME NOT NULL,
    failed_attempts INT NOT NULL DEFAULT 0,
    locked_until    DATETIME NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS candidates (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    party        VARCHAR(255) NOT NULL DEFAULT '',
    position     VARCHAR(255) NOT NULL,
    constituency VARCHAR(255) NOT NULL DEFAULT ''
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS ballots (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    candidate_id INT NOT NULL,
    cast_at      DATETIME NOT NULL,
    FOREIGN KEY (candidate_id) REFERENCES candidates(id)
) ENGINE=InnoDB;

-- Records authentication EVENTS, never which candidate was chosen.
CREATE TABLE IF NOT EXISTS audit_log (
    id         INT AUTO_INCREMENT PRIMARY KEY,
    voter_id   VARCHAR(64),
    event_type VARCHAR(64) NOT NULL,
    detail     TEXT,
    ip_address VARCHAR(64),
    created_at DATETIME NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS admins (
    id            INT AUTO_INCREMENT PRIMARY KEY,
    username      VARCHAR(255) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS flagged_duplicates (
    id                 INT AUTO_INCREMENT PRIMARY KEY,
    attempted_voter_id VARCHAR(64) NOT NULL,
    attempted_name     VARCHAR(255) NOT NULL,
    matched_voter_id   VARCHAR(64) NOT NULL,
    distance           FLOAT NOT NULL,
    photo_base64       MEDIUMTEXT NULL,
    flagged_at         DATETIME NOT NULL
) ENGINE=InnoDB;

-- One-time passwords (only a keyed hash of the code is stored)
CREATE TABLE IF NOT EXISTS otp_codes (
    id         INT AUTO_INCREMENT PRIMARY KEY,
    subject    VARCHAR(255) NOT NULL,
    purpose    VARCHAR(16)  NOT NULL,
    contact    VARCHAR(255) NOT NULL,
    code_hash  CHAR(64)     NOT NULL,
    attempts   INT          NOT NULL DEFAULT 0,
    used       TINYINT(1)   NOT NULL DEFAULT 0,
    created_at DATETIME     NOT NULL,
    expires_at DATETIME     NOT NULL,
    INDEX idx_subject_purpose (subject, purpose)
) ENGINE=InnoDB;

-- Single-row table holding the current election phase:
-- 'registration' | 'voting' | 'results'
CREATE TABLE IF NOT EXISTS election_settings (
    id    INT PRIMARY KEY DEFAULT 1,
    phase VARCHAR(32) NOT NULL DEFAULT 'registration'
) ENGINE=InnoDB;

INSERT INTO election_settings (id, phase)
SELECT 1, 'registration'
WHERE NOT EXISTS (SELECT 1 FROM election_settings WHERE id = 1);
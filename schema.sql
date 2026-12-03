
DROP TABLE IF EXISTS membership_sync;
DROP TABLE IF EXISTS treasurer_appointments;
DROP TABLE IF EXISTS director_appointments;
DROP TABLE IF EXISTS member_register_details;
DROP TABLE IF EXISTS member_register_snapshots;

drop table if exists member;
create table member (
  id integer primary key autoincrement,
  username text not null unique,
  realname text not null,
  nickname text not null,
  email text not null,
  irc text,
  twitter text,
  github text,
  address text not null,
  key integer not null,
  adm integer not null,
  remote integer not null,
  oidc_issuer text,
  oidc_subject text
);
CREATE UNIQUE INDEX member_oidc_identity ON member (oidc_issuer, oidc_subject);

CREATE TABLE membership_sync (
    username TEXT PRIMARY KEY REFERENCES member(username),
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    revoke_director INTEGER NOT NULL DEFAULT 0,
    director_after INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS director_appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        member_id INTEGER NOT NULL REFERENCES member(id),
        appointed_on TEXT NOT NULL,
        appointed_by TEXT NOT NULL,
        appointment_recorded_at INTEGER NOT NULL,
        ceased_on TEXT,
        ceased_by TEXT,
        cessation_recorded_at INTEGER,
        register_name TEXT
    );

CREATE UNIQUE INDEX IF NOT EXISTS current_director_appointment
        ON director_appointments (member_id) WHERE ceased_on IS NULL;

CREATE TABLE IF NOT EXISTS treasurer_appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        director_appointment_id INTEGER NOT NULL REFERENCES director_appointments(id),
        appointed_on TEXT NOT NULL,
        appointed_by TEXT NOT NULL,
        appointment_recorded_at INTEGER NOT NULL,
        ceased_on TEXT,
        ceased_by TEXT,
        cessation_recorded_at INTEGER
    );

CREATE UNIQUE INDEX IF NOT EXISTS current_treasurer_appointment
        ON treasurer_appointments ((1)) WHERE ceased_on IS NULL;

drop table if exists payment;
create table payment (
  id integer primary key autoincrement,
  username text,
  month integer,
  year integer,
  recorded integer,
  admin text
);

drop table if exists status;
create table status (
  id integer primary key autoincrement,
  state integer,
  message text,
  username text,
  thetime integer
);

DROP TABLE IF EXISTS events;
CREATE TABLE events (
       id integer primary key autoincrement, 
       name text not null, 
       type text not null, 
       timestamp integer, 
       extra text
);

DROP TABLE IF EXISTS treasurer;
CREATE TABLE treasurer (
       id integer primary key autoincrement,
       user text not null,
       begin integer not null, -- UNIX timestamp
       end integer -- UNIX timestamp
);
-- Tom 18th Feb 2014 -> AGM?? or maybe now
-- Ed -  well not yet. Might have to make treasurer functions available to all admins


DROP TABLE IF EXISTS balance;
CREATE TABLE balance (
       id integer primary key autoincrement,
       time integer not null, 
       balance text not null,
       user text not null
);

DROP TABLE IF EXISTS dismembered;
CREATE TABLE dismembered (
       id integer primary key autoincrement,
       user text not null,
       timestamp integer not null, -- UNIX timestamp
       reason text not null,
       date_reset integer, -- UNIX timestamp
       reason_reset text,
       terminated_by text,
       reinstated_by text,
       register_name text
);

CREATE TABLE member_register_details (
    username TEXT PRIMARY KEY REFERENCES member(username),
    legal_name TEXT NOT NULL,
    postal_address TEXT NOT NULL,
    email TEXT NOT NULL,
    verified_at INTEGER NOT NULL
);

CREATE TABLE member_register_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at INTEGER NOT NULL,
    captured_by TEXT NOT NULL,
    register_json TEXT NOT NULL,
    register_type TEXT NOT NULL DEFAULT 'members'
);

DROP TABLE IF EXISTS door_codes;
CREATE TABLE door_codes (
       id integer primary key autoincrement,
       user text not null,
       code text not null,
       created integer not null,
       used integer
);   

DROP TABLE IF EXISTS email_events;
CREATE TABLE email_events (
       code text primary key,
       description text,
       def integer not null
       );

DROP TABLE IF EXISTS email_prefs;
CREATE TABLE email_prefs (
       user text not null,
       code text not null,
       pref integer not null
       );

DROP TABLE IF EXISTS application;
CREATE TABLE application (
    id integer primary key autoincrement,
    accepted integer not null default 0,
    username text not null,
    realname text not null,
    nickname text not null,
    email text not null,
    address text not null,
    received integer not null default 0,
    ignored integer not null default 0,
    ignored_by text,
    oidc_issuer text,
    oidc_subject text,
    membership_type text CHECK (membership_type IN ('standard', 'remote')),
    adult_confirmed integer not null default 0,
    distance_confirmed integer not null default 0,
    articles_agreed integer not null default 0,
    decided_at integer,
    decided_by text,
    notified_at integer,
    notified_by text,
    decision_note text
);
CREATE UNIQUE INDEX application_oidc_identity ON application (oidc_issuer, oidc_subject)
    WHERE accepted=0 AND ignored=0;

DROP TABLE IF EXISTS url_codes;
CREATE TABLE url_codes (
       id integer primary key autoincrement,
       code text not null,
       username text not null
       );
CREATE TABLE IF NOT EXISTS application_email_outbox (
    application_id INTEGER NOT NULL REFERENCES application(id),
    kind TEXT NOT NULL CHECK (kind IN ('received', 'accepted', 'rejected')),
    queued_at INTEGER NOT NULL DEFAULT (unixepoch()),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'failed', 'accepted', 'manual', 'expired')),
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    last_attempt_at INTEGER,
    smtp_accepted_at INTEGER,
    error TEXT,
    director_message TEXT,
    PRIMARY KEY (application_id, kind)
);

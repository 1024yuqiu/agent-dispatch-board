PRAGMA application_id = 1146310722;
BEGIN TRANSACTION;
CREATE TABLE board_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "board_meta" VALUES('schema_owner','agent-dispatch-board');
INSERT INTO "board_meta" VALUES('legacy_events_through','48');
CREATE TABLE brief_revisions (
    task_id    INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    revision   INTEGER NOT NULL CHECK (revision >= 1),
    title      TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    sha256     TEXT    NOT NULL CHECK (length(sha256) = 64),
    created_by TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (task_id, revision)
);
INSERT INTO "brief_revisions" VALUES(1,1,'plain done','v1','250c82393730fc99155a54e5e29ca76b29dcfac3e3257b0bad03886105e1c353','planner','2025-01-06T09:00:07.000000Z');
INSERT INTO "brief_revisions" VALUES(2,1,'done after a revision under the grant','v1','bc010deb88fc9b1d95292f331dd94f120b5492e049100b6b00b85f31434dcfa0','planner','2025-01-06T09:00:28.000000Z');
INSERT INTO "brief_revisions" VALUES(2,2,'done after a revision under the grant','v2','686cc9b25b00d8862be35ad9d3cfa4b6fac2732bdbe050bbee8bd2415dda96f5','planner','2025-01-06T09:00:42.000000Z');
INSERT INTO "brief_revisions" VALUES(3,1,'reopened','v1','a66d6d39fe30396657d626f80264fe5ecde21335e5cab83892b43882a562e825','planner','2025-01-06T09:01:03.000000Z');
INSERT INTO "brief_revisions" VALUES(3,2,'reopened','v2','694b9cf38e6309bc8eaf0e92ac7856f0cb34de32c02f14b6525b42a81f62f6f9','planner','2025-01-06T09:01:24.000000Z');
INSERT INTO "brief_revisions" VALUES(4,1,'live grant, newer brief','v1','6b9fbdccd4224bf40ccea1ae0f2815a1ce0cb32e17ea1b4a89689a5de6f9fd5e','planner','2025-01-06T09:01:31.000000Z');
INSERT INTO "brief_revisions" VALUES(4,2,'live grant, newer brief','v2','88095dc7c9647bde183a3ded1043acb7bc571939aa552b93915be4a1743214bf','planner','2025-01-06T09:01:45.000000Z');
INSERT INTO "brief_revisions" VALUES(5,1,'running','v1','9adace99fdf0455e30b2bd59b13643ff384d1030ef1829e8614dec6d27bb2d73','planner','2025-01-06T09:01:52.000000Z');
INSERT INTO "brief_revisions" VALUES(6,1,'drift','v1','5dc17b288aae048eefa8e7b35ee45da0b4b51007be70d581ad94acb3873a9901','planner','2025-01-06T09:02:13.000000Z');
INSERT INTO "brief_revisions" VALUES(6,2,'drift','v2','ea958cef5d1640de6ed843eb06b3b0d3222dd3a5bfa1a9cd95472ebf4ba238d0','planner','2025-01-06T09:02:34.000000Z');
INSERT INTO "brief_revisions" VALUES(7,1,'checker','v1','8c6af50bc206c81547d7c72006ef2c69abf4cb03a3ead17362ee8d366ece55f4','planner','2025-01-06T09:02:48.000000Z');
INSERT INTO "brief_revisions" VALUES(8,1,'reviewed','v1','25118364bd7722e342e9eb9ccb291e9ec81780028035ceab7168e7a5650d4bfe','planner','2025-01-06T09:03:23.000000Z');
INSERT INTO "brief_revisions" VALUES(9,1,'third release: reviewed','v1','1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b','planner','2025-01-07T09:00:07.000000Z');
INSERT INTO "brief_revisions" VALUES(10,1,'third release: reopened','v1','b0b13cbefd3ae37cb3262466c1b0d22483c20ee24deabfb0d8fef700f5cfe311','planner','2025-01-07T09:00:35.000000Z');
INSERT INTO "brief_revisions" VALUES(10,2,'third release: reopened','v2','049424812de44da7ed3c36d709b7b68074a515ab69dee264e1ebceaf29173c69','planner','2025-01-07T09:00:56.000000Z');
CREATE TABLE "events" (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    ts      TEXT    NOT NULL,
    actor   TEXT    NOT NULL,
    type    TEXT    NOT NULL CHECK (type IN (
                'created', 'revised', 'claimed', 'renewed', 'progress', 'status', 'note',
                'artifact', 'released', 'lease_expired', 'claim_rejected', 'fence_rejected',
                'force_takeover', 'acknowledged', 'revoked', 'reviewed')),
    data    TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(data))
);
INSERT INTO "events" VALUES(1,1,'2025-01-06T09:00:07.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"250c82393730fc99155a54e5e29ca76b29dcfac3e3257b0bad03886105e1c353","title":"plain done"}');
INSERT INTO "events" VALUES(2,1,'2025-01-06T09:00:14.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:00:14.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"250c82393730fc99155a54e5e29ca76b29dcfac3e3257b0bad03886105e1c353","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(3,1,'2025-01-06T09:00:14.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(4,1,'2025-01-06T09:00:21.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":1,"to":"done"}');
INSERT INTO "events" VALUES(5,1,'2025-01-06T09:00:21.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(6,2,'2025-01-06T09:00:28.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"bc010deb88fc9b1d95292f331dd94f120b5492e049100b6b00b85f31434dcfa0","title":"done after a revision under the grant"}');
INSERT INTO "events" VALUES(7,2,'2025-01-06T09:00:35.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:00:35.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"bc010deb88fc9b1d95292f331dd94f120b5492e049100b6b00b85f31434dcfa0","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(8,2,'2025-01-06T09:00:35.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(9,2,'2025-01-06T09:00:42.000000Z','planner','revised','{"generation":1,"holder":"worker-a","holder_must_ack":true,"previous_revision":1,"revision":2,"sha256":"686cc9b25b00d8862be35ad9d3cfa4b6fac2732bdbe050bbee8bd2415dda96f5","title":"done after a revision under the grant"}');
INSERT INTO "events" VALUES(10,2,'2025-01-06T09:00:49.000000Z','worker-a','acknowledged','{"generation":1,"previous_revision":1,"revision":2,"sha256":"686cc9b25b00d8862be35ad9d3cfa4b6fac2732bdbe050bbee8bd2415dda96f5"}');
INSERT INTO "events" VALUES(11,2,'2025-01-06T09:00:56.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":2,"to":"done"}');
INSERT INTO "events" VALUES(12,2,'2025-01-06T09:00:56.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(13,3,'2025-01-06T09:01:03.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"a66d6d39fe30396657d626f80264fe5ecde21335e5cab83892b43882a562e825","title":"reopened"}');
INSERT INTO "events" VALUES(14,3,'2025-01-06T09:01:10.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:01:10.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"a66d6d39fe30396657d626f80264fe5ecde21335e5cab83892b43882a562e825","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(15,3,'2025-01-06T09:01:10.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(16,3,'2025-01-06T09:01:17.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":1,"to":"done"}');
INSERT INTO "events" VALUES(17,3,'2025-01-06T09:01:17.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(18,3,'2025-01-06T09:01:24.000000Z','planner','revised','{"previous_revision":1,"revision":2,"sha256":"694b9cf38e6309bc8eaf0e92ac7856f0cb34de32c02f14b6525b42a81f62f6f9","title":"reopened"}');
INSERT INTO "events" VALUES(19,3,'2025-01-06T09:01:24.000000Z','planner','revoked','{"generation":1,"holder":"worker-a","progress_reset":100,"reason":"reopen"}');
INSERT INTO "events" VALUES(20,3,'2025-01-06T09:01:24.000000Z','planner','status','{"cause":"reopen","from":"done","to":"queued"}');
INSERT INTO "events" VALUES(21,4,'2025-01-06T09:01:31.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"6b9fbdccd4224bf40ccea1ae0f2815a1ce0cb32e17ea1b4a89689a5de6f9fd5e","title":"live grant, newer brief"}');
INSERT INTO "events" VALUES(22,4,'2025-01-06T09:01:38.000000Z','worker-b','claimed','{"expires_at":"2025-01-06T10:01:38.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"6b9fbdccd4224bf40ccea1ae0f2815a1ce0cb32e17ea1b4a89689a5de6f9fd5e","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(23,4,'2025-01-06T09:01:38.000000Z','worker-b','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(24,4,'2025-01-06T09:01:45.000000Z','planner','revised','{"generation":1,"holder":"worker-b","holder_must_ack":true,"previous_revision":1,"revision":2,"sha256":"88095dc7c9647bde183a3ded1043acb7bc571939aa552b93915be4a1743214bf","title":"live grant, newer brief"}');
INSERT INTO "events" VALUES(25,5,'2025-01-06T09:01:52.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"9adace99fdf0455e30b2bd59b13643ff384d1030ef1829e8614dec6d27bb2d73","title":"running"}');
INSERT INTO "events" VALUES(26,5,'2025-01-06T09:01:59.000000Z','worker-b','claimed','{"expires_at":"2025-01-06T10:01:59.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"9adace99fdf0455e30b2bd59b13643ff384d1030ef1829e8614dec6d27bb2d73","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(27,5,'2025-01-06T09:01:59.000000Z','worker-b','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(28,5,'2025-01-06T09:02:06.000000Z','worker-b','progress','{"generation":1,"message":null,"percent":50}');
INSERT INTO "events" VALUES(29,6,'2025-01-06T09:02:13.000000Z','planner','created','{"acceptance":"review","labels":[],"priority":0,"revision":1,"sha256":"5dc17b288aae048eefa8e7b35ee45da0b4b51007be70d581ad94acb3873a9901","title":"drift"}');
INSERT INTO "events" VALUES(30,6,'2025-01-06T09:02:20.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:02:20.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"5dc17b288aae048eefa8e7b35ee45da0b4b51007be70d581ad94acb3873a9901","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(31,6,'2025-01-06T09:02:20.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(32,6,'2025-01-06T09:02:27.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":1,"to":"done"}');
INSERT INTO "events" VALUES(33,6,'2025-01-06T09:02:27.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(34,6,'2025-01-06T09:02:34.000000Z','planner','revised','{"previous_revision":1,"revision":2,"sha256":"ea958cef5d1640de6ed843eb06b3b0d3222dd3a5bfa1a9cd95472ebf4ba238d0","title":"drift"}');
INSERT INTO "events" VALUES(35,6,'2025-01-06T09:02:41.000000Z','planner','reviewed','{"checker":null,"done_by":"worker-a","generation":1,"reason":"looks right","revision":2,"verdict":"accepted"}');
INSERT INTO "events" VALUES(36,7,'2025-01-06T09:02:48.000000Z','planner','created','{"acceptance":"checker:artifact-sha256","labels":[],"priority":0,"revision":1,"sha256":"8c6af50bc206c81547d7c72006ef2c69abf4cb03a3ead17362ee8d366ece55f4","title":"checker"}');
INSERT INTO "events" VALUES(37,7,'2025-01-06T09:02:55.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:02:55.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"8c6af50bc206c81547d7c72006ef2c69abf4cb03a3ead17362ee8d366ece55f4","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(38,7,'2025-01-06T09:02:55.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(39,7,'2025-01-06T09:03:02.000000Z','worker-a','artifact','{"generation":1,"name":"result","sha256":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","uri":"artifact://result"}');
INSERT INTO "events" VALUES(40,7,'2025-01-06T09:03:09.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":1,"to":"done"}');
INSERT INTO "events" VALUES(41,7,'2025-01-06T09:03:09.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(42,7,'2025-01-06T09:03:16.000000Z','planner','reviewed','{"checker":"artifact-sha256","done_by":"worker-a","generation":1,"reason":"artifact result carries a sha256","revision":1,"verdict":"accepted"}');
INSERT INTO "events" VALUES(43,8,'2025-01-06T09:03:23.000000Z','planner','created','{"acceptance":"review","labels":[],"priority":0,"revision":1,"sha256":"25118364bd7722e342e9eb9ccb291e9ec81780028035ceab7168e7a5650d4bfe","title":"reviewed"}');
INSERT INTO "events" VALUES(44,8,'2025-01-06T09:03:30.000000Z','worker-a','claimed','{"expires_at":"2025-01-06T10:03:30.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"25118364bd7722e342e9eb9ccb291e9ec81780028035ceab7168e7a5650d4bfe","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(45,8,'2025-01-06T09:03:30.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(46,8,'2025-01-06T09:03:37.000000Z','worker-a','status','{"cause":"report","from":"running","generation":1,"revision":1,"to":"done"}');
INSERT INTO "events" VALUES(47,8,'2025-01-06T09:03:37.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(48,8,'2025-01-06T09:03:44.000000Z','planner','reviewed','{"checker":null,"done_by":"worker-a","generation":1,"reason":"looks right","revision":1,"verdict":"accepted"}');
INSERT INTO "events" VALUES(49,9,'2025-01-07T09:00:07.000000Z','planner','created','{"acceptance":"review","labels":[],"priority":0,"revision":1,"sha256":"1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b","title":"third release: reviewed"}');
INSERT INTO "events" VALUES(50,9,'2025-01-07T09:00:14.000000Z','worker-a','claimed','{"expires_at":"2025-01-07T10:00:14.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(51,9,'2025-01-07T09:00:14.000000Z','worker-a','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(52,9,'2025-01-07T09:00:21.000000Z','worker-a','status','{"cause":"report","claimed_revision":1,"from":"running","generation":1,"presented_revision":1,"revision":1,"sha256":"1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b","to":"done"}');
INSERT INTO "events" VALUES(53,9,'2025-01-07T09:00:21.000000Z','worker-a','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(54,9,'2025-01-07T09:00:28.000000Z','planner','reviewed','{"checker":null,"completion_event_id":52,"done_by":"worker-a","generation":1,"method":"review","reason":"looks right","revision":1,"sha256":"1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b","verdict":"accepted"}');
INSERT INTO "events" VALUES(55,10,'2025-01-07T09:00:35.000000Z','planner','created','{"labels":[],"priority":0,"revision":1,"sha256":"b0b13cbefd3ae37cb3262466c1b0d22483c20ee24deabfb0d8fef700f5cfe311","title":"third release: reopened"}');
INSERT INTO "events" VALUES(56,10,'2025-01-07T09:00:42.000000Z','worker-b','claimed','{"expires_at":"2025-01-07T10:00:42.000000Z","forced":false,"from_status":"queued","generation":1,"revision":1,"sha256":"b0b13cbefd3ae37cb3262466c1b0d22483c20ee24deabfb0d8fef700f5cfe311","ttl_seconds":3600.0}');
INSERT INTO "events" VALUES(57,10,'2025-01-07T09:00:42.000000Z','worker-b','status','{"cause":"claim","from":"queued","generation":1,"to":"running"}');
INSERT INTO "events" VALUES(58,10,'2025-01-07T09:00:49.000000Z','worker-b','status','{"cause":"report","claimed_revision":1,"from":"running","generation":1,"presented_revision":1,"revision":1,"sha256":"b0b13cbefd3ae37cb3262466c1b0d22483c20ee24deabfb0d8fef700f5cfe311","to":"done"}');
INSERT INTO "events" VALUES(59,10,'2025-01-07T09:00:49.000000Z','worker-b','released','{"generation":1,"reason":"done"}');
INSERT INTO "events" VALUES(60,10,'2025-01-07T09:00:56.000000Z','planner','revised','{"previous_revision":1,"revision":2,"sha256":"049424812de44da7ed3c36d709b7b68074a515ab69dee264e1ebceaf29173c69","title":"third release: reopened"}');
INSERT INTO "events" VALUES(61,10,'2025-01-07T09:00:56.000000Z','planner','revoked','{"generation":1,"holder":"worker-b","progress_reset":100,"reason":"reopen"}');
INSERT INTO "events" VALUES(62,10,'2025-01-07T09:00:56.000000Z','planner','status','{"cause":"reopen","from":"done","to":"queued"}');
CREATE TABLE idempotency_keys (
    actor          TEXT    NOT NULL,
    key            TEXT    NOT NULL,
    operation      TEXT    NOT NULL,
    request_sha256 TEXT    NOT NULL CHECK (length(request_sha256) = 64),
    task_id        INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    generation     INTEGER,
    created_at     TEXT    NOT NULL, outcome TEXT
    CHECK (outcome IS NULL OR json_valid(outcome)),
    PRIMARY KEY (actor, key)
);
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO "schema_migrations" VALUES(1,'initial','2026-12-13T12:25:41.002412Z');
INSERT INTO "schema_migrations" VALUES(2,'board_marker','2026-12-13T12:25:41.003078Z');
INSERT INTO "schema_migrations" VALUES(3,'revision_binding_and_review','2026-12-13T12:25:41.007008Z');
INSERT INTO "schema_migrations" VALUES(4,'legacy_grant_bindings','2026-12-13T12:25:41.648326Z');
INSERT INTO "schema_migrations" VALUES(5,'completion_record','2026-12-13T12:25:41.654239Z');
INSERT INTO "schema_migrations" VALUES(6,'idempotent_outcomes','2026-12-13T12:25:41.655169Z');
CREATE TABLE tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    status            TEXT    NOT NULL
                      CHECK (status IN ('queued', 'running', 'blocked', 'done', 'failed')),
    priority          INTEGER NOT NULL DEFAULT 0,
    labels            TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(labels)),
    created_by        TEXT    NOT NULL,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    current_revision  INTEGER NOT NULL CHECK (current_revision >= 1),
    generation        INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    lease_owner       TEXT,
    lease_expires_at  TEXT,
    generation_holder TEXT,
    progress          INTEGER CHECK (progress IS NULL OR progress BETWEEN 0 AND 100), claimed_revision INTEGER, claimed_sha256 TEXT
    CHECK (claimed_sha256 IS NULL OR length(claimed_sha256) = 64), acceptance TEXT, review_state TEXT
    CHECK (review_state IS NULL OR review_state IN ('accepted', 'rejected')), completion_event_id INTEGER, completed_revision INTEGER, completed_sha256 TEXT
    CHECK (completed_sha256 IS NULL OR length(completed_sha256) = 64), review_method TEXT
    CHECK (review_method IS NULL OR review_method IN ('review', 'trusted_check', 'evidence_check')),
    CHECK ((lease_owner IS NULL) = (lease_expires_at IS NULL)),
    -- Fail-closed creation: a task row cannot be committed unless the brief revision it points
    -- at exists. Deferred so the task and its first revision can be written in one transaction.
    FOREIGN KEY (id, current_revision)
        REFERENCES brief_revisions (task_id, revision) DEFERRABLE INITIALLY DEFERRED
);
INSERT INTO "tasks" VALUES(1,'done',0,'[]','planner','2025-01-06T09:00:07.000000Z','2025-01-06T09:00:21.000000Z',1,1,NULL,NULL,'worker-a',100,1,'250c82393730fc99155a54e5e29ca76b29dcfac3e3257b0bad03886105e1c353',NULL,NULL,4,1,'250c82393730fc99155a54e5e29ca76b29dcfac3e3257b0bad03886105e1c353',NULL);
INSERT INTO "tasks" VALUES(2,'done',0,'[]','planner','2025-01-06T09:00:28.000000Z','2025-01-06T09:00:56.000000Z',2,1,NULL,NULL,'worker-a',100,2,'686cc9b25b00d8862be35ad9d3cfa4b6fac2732bdbe050bbee8bd2415dda96f5',NULL,NULL,11,2,'686cc9b25b00d8862be35ad9d3cfa4b6fac2732bdbe050bbee8bd2415dda96f5',NULL);
INSERT INTO "tasks" VALUES(3,'queued',0,'[]','planner','2025-01-06T09:01:03.000000Z','2025-01-06T09:01:24.000000Z',2,1,NULL,NULL,NULL,NULL,1,'a66d6d39fe30396657d626f80264fe5ecde21335e5cab83892b43882a562e825',NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "tasks" VALUES(4,'running',0,'[]','planner','2025-01-06T09:01:31.000000Z','2025-01-06T09:01:45.000000Z',2,1,'worker-b','2025-01-06T10:01:38.000000Z','worker-b',NULL,1,'6b9fbdccd4224bf40ccea1ae0f2815a1ce0cb32e17ea1b4a89689a5de6f9fd5e',NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "tasks" VALUES(5,'running',0,'[]','planner','2025-01-06T09:01:52.000000Z','2025-01-06T09:02:06.000000Z',1,1,'worker-b','2025-01-06T10:01:59.000000Z','worker-b',50,1,'9adace99fdf0455e30b2bd59b13643ff384d1030ef1829e8614dec6d27bb2d73',NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "tasks" VALUES(6,'done',0,'[]','planner','2025-01-06T09:02:13.000000Z','2025-01-06T09:02:41.000000Z',2,1,NULL,NULL,'worker-a',100,1,'5dc17b288aae048eefa8e7b35ee45da0b4b51007be70d581ad94acb3873a9901','review','accepted',32,1,'5dc17b288aae048eefa8e7b35ee45da0b4b51007be70d581ad94acb3873a9901','review');
INSERT INTO "tasks" VALUES(7,'done',0,'[]','planner','2025-01-06T09:02:48.000000Z','2025-01-06T09:03:16.000000Z',1,1,NULL,NULL,'worker-a',100,1,'8c6af50bc206c81547d7c72006ef2c69abf4cb03a3ead17362ee8d366ece55f4','evidence:artifact-sha256','accepted',40,1,'8c6af50bc206c81547d7c72006ef2c69abf4cb03a3ead17362ee8d366ece55f4','evidence_check');
INSERT INTO "tasks" VALUES(8,'done',0,'[]','planner','2025-01-06T09:03:23.000000Z','2025-01-06T09:03:44.000000Z',1,1,NULL,NULL,'worker-a',100,1,'25118364bd7722e342e9eb9ccb291e9ec81780028035ceab7168e7a5650d4bfe','review','accepted',46,1,'25118364bd7722e342e9eb9ccb291e9ec81780028035ceab7168e7a5650d4bfe','review');
INSERT INTO "tasks" VALUES(9,'done',0,'[]','planner','2025-01-07T09:00:07.000000Z','2025-01-07T09:00:28.000000Z',1,1,NULL,NULL,'worker-a',100,1,'1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b','review','accepted',52,1,'1371402bb81e464905852f4051a29215b57d8c97a6da59b8bb8ba3de66f2768b','review');
INSERT INTO "tasks" VALUES(10,'queued',0,'[]','planner','2025-01-07T09:00:35.000000Z','2025-01-07T09:00:56.000000Z',2,1,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
CREATE INDEX idx_tasks_status ON tasks (status, priority DESC, id);
CREATE INDEX idx_tasks_lease ON tasks (lease_expires_at) WHERE lease_owner IS NOT NULL;
CREATE TRIGGER tasks_generation_monotonic
BEFORE UPDATE OF generation ON tasks
WHEN NEW.generation < OLD.generation
BEGIN
    SELECT RAISE(ABORT, 'generation must never decrease');
END;
CREATE TRIGGER brief_revisions_sequential
BEFORE INSERT ON brief_revisions
WHEN NEW.revision <> COALESCE(
    (SELECT MAX(revision) FROM brief_revisions WHERE task_id = NEW.task_id), 0) + 1
BEGIN
    SELECT RAISE(ABORT, 'brief revisions must be appended in order');
END;
CREATE TRIGGER brief_revisions_no_update
BEFORE UPDATE ON brief_revisions
BEGIN
    SELECT RAISE(ABORT, 'brief revisions are immutable');
END;
CREATE TRIGGER brief_revisions_no_delete
BEFORE DELETE ON brief_revisions
BEGIN
    SELECT RAISE(ABORT, 'brief revisions are immutable');
END;
CREATE TRIGGER tasks_no_delete
BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'tasks cannot be deleted');
END;
CREATE INDEX idx_events_task ON events (task_id, id);
CREATE INDEX idx_events_type ON events (type);
CREATE TRIGGER events_no_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'the event log is append-only');
END;
CREATE TRIGGER events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'the event log is append-only');
END;
CREATE TRIGGER idempotency_keys_no_update
BEFORE UPDATE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;
CREATE TRIGGER idempotency_keys_no_delete
BEFORE DELETE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('events',62);
INSERT INTO "sqlite_sequence" VALUES('tasks',10);
COMMIT;

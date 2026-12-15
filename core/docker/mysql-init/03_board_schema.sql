-- The board's tables. These are their only definitions: core/board-service/main.py creates none
-- and refuses to start when one is missing. The routers use the last three as well.

-- Append-only gist history, including optional full detail behind each G-label.
-- Recent-view replacement and claim expiry do not delete these persisted rows.
CREATE TABLE IF NOT EXISTS board_gists (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  board_id      VARCHAR(64)  NOT NULL,
  thread_id     VARCHAR(64)  NOT NULL,
  type          VARCHAR(32)  NOT NULL,
  content       TEXT         NOT NULL,
  ts_epoch      DOUBLE       NOT NULL,
  expires_at    DOUBLE,
  delegation_id VARCHAR(128),
  detail        LONGTEXT,
  INDEX ix_board_ts (board_id, ts_epoch),
  INDEX ix_board_type (board_id, type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Queued events an agent was already shown mid-turn, so its router does not prompt with them again.
CREATE TABLE IF NOT EXISTS shown (
  event_id BIGINT NOT NULL,
  agent VARCHAR(128) NOT NULL,
  shown_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (event_id, agent),
  KEY ix_agent (agent)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One short lease per agent keeps concurrent MCP wrappers from draining the same notices.
CREATE TABLE IF NOT EXISTS pending_leases (
  agent VARCHAR(128) NOT NULL,
  lease_token CHAR(32) NOT NULL,
  lease_until DOUBLE NOT NULL,
  PRIMARY KEY (agent),
  KEY ix_lease_until (lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The newest gist each agent has been shown on each board (and, under a separate key, its pinned phase).
CREATE TABLE IF NOT EXISTS board_cursor (
  agent VARCHAR(128) NOT NULL,
  board_id VARCHAR(64) NOT NULL,
  gist_id BIGINT NOT NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
             ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (agent, board_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

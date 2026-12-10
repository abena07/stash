-- notes remember the thread they were written in, so deleting a thread on a drop
-- removes only that thread's notes, not notes on the same links from other threads
ALTER TABLE notes ADD COLUMN thread_id bigint;
CREATE INDEX notes_thread_idx ON notes (thread_id);

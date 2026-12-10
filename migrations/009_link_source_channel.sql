-- the channel a link was saved in, so a drop can link back to the original post (where a
-- thread keeps notes) even if the read-later channel changes later. null for older links,
-- which fall back to the drop's channel.
ALTER TABLE links ADD COLUMN source_channel_id bigint;

-- Chats about a collection or several videos (see Chat.collectionId /
-- Chat.scopeVideoIds in schema.ts). IF NOT EXISTS so it is safe where the
-- columns were added ahead of the migrator.
ALTER TABLE "Chat" ADD COLUMN IF NOT EXISTS "collectionId" varchar(64);--> statement-breakpoint
ALTER TABLE "Chat" ADD COLUMN IF NOT EXISTS "scopeVideoIds" json;

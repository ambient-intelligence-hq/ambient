CREATE TABLE "ResultFeedback" (
	"comment" text,
	"id" uuid PRIMARY KEY DEFAULT gen_random_uuid() NOT NULL,
	"itemId" varchar(200) NOT NULL,
	"pageId" varchar(32) NOT NULL,
	"updatedAt" timestamp DEFAULT now() NOT NULL,
	"userId" uuid NOT NULL,
	"verdict" varchar(32) NOT NULL
);
--> statement-breakpoint
ALTER TABLE "ResultFeedback" ADD CONSTRAINT "ResultFeedback_pageId_ResultPage_id_fk" FOREIGN KEY ("pageId") REFERENCES "public"."ResultPage"("id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
ALTER TABLE "ResultFeedback" ADD CONSTRAINT "ResultFeedback_userId_User_id_fk" FOREIGN KEY ("userId") REFERENCES "public"."User"("id") ON DELETE no action ON UPDATE no action;--> statement-breakpoint
CREATE UNIQUE INDEX "ResultFeedback_page_item_user" ON "ResultFeedback" USING btree ("pageId","itemId","userId");
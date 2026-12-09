# Release Notes - 7.16.1

**The admin panel stays available when Hardcover asks BookBridge to retry later.**

In 7.16.0, a long Hardcover rate limit could delay BookBridge startup for hours.

## Fixed

- **Hardcover rate limits no longer block startup.** BookBridge opens the admin panel while integration connection checks run in the background. A long Hardcover retry delay pauses requests for the affected token until that delay expires. [#658](https://github.com/cporcellijr/bookbridge/issues/658)

## Upgrading

Pull the 7.16.1 image and recreate the BookBridge container. Your existing configuration and database carry over. Bridge Sync 0.9.28 is compatible.

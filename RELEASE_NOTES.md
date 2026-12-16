# Release Notes - 7.17.1

**Kindle sync is turned off to protect your Amazon account.**

Amazon removed the Kindle devices BookBridge had registered for 7.17.0's stock Kindle support. BookBridge reaches Kindle through Amazon's unofficial app interface, so this release stops contacting Amazon entirely rather than risk readers' accounts.

## Changed

- **Kindle sync is turned off.** Amazon removed the Kindle devices BookBridge had registered. BookBridge reaches Kindle through Amazon's unofficial app interface, and continuing to use it could put your Amazon account at risk, so this version no longer contacts Amazon at all: Kindle position and highlight sync, sending books and connecting a new Kindle are switched off, and Settings and Account → Integrations say so. Your other services are unaffected. Your saved Kindle connection stays stored and you can still disconnect it. If Amazon still lists a BookBridge device under **Manage Your Content and Devices**, you can remove it there.

## Upgrading

Pull the 7.17.1 image and recreate the BookBridge container. Your existing configuration and database carry over. Bridge Sync 0.9.31 is compatible.

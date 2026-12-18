# Updating Your Rig

New versions of SAVIOUR are published as releases (v0.13, v0.14, ...). A rig updates itself from the web page: the computer you have the page open on downloads the release from the internet and hands it to the controller, so the rig itself never needs an internet connection. The controller installs it and restarts, and then brings every module onto the same version by itself.

Rigs only ever take full releases from the main branch - never work in progress.

## Before you update

- Stop any recording session. The update button is greyed out while a session is running, because the controller and every module restart.
- Log in as admin.
- Allow a few minutes in which you won't record. The controller is back in about a minute; modules update two at a time and take a minute or two each, so a large rig takes longer.
- The computer running the browser needs internet access. If it doesn't have any, see [Updating without internet](#updating-without-internet) below.

## Updating from the web page

1. Go to the System page and click "Update" to open the Software Update panel. If a new release is out, the version under the SAVIOUR logo in the sidebar also shows "v0.14 available" (or similar) - clicking it takes you to the System page.
2. The Releases box at the top of the panel checks for new releases by itself once a day. Click "Check for updates" to check now.
3. If a release is available, it shows its number, date and size, with a "What's new" link to its release notes. Click "Update rig to v0.14".
4. Read the confirmation and click "Update rig".
5. Keep the page open while it downloads and sends the release to the controller. The progress bar shows how far it has got, and you can cancel during the download.
6. The controller installs the release and restarts. The page reconnects on its own after about a minute and reloads on the new version.
7. The modules then update by themselves, two at a time. The System page shows each one: "UPDATING" while it updates, then its new version.

You don't need to do anything for the modules. Once every module is on the new version the rig check is clear and you can record again.

If the box says "Up to date", your rig already runs the newest release. If it says the rig runs a development build, it is on code newer than the latest release (common on a test rig) and there is nothing to install.

## What happens during an update

- The download is checked against the published checksum before the controller accepts it, so a broken download is refused rather than installed.
- The controller saves a backup of its current version before installing, so you can go back (see [Going back to the previous version](#going-back-to-the-previous-version)).
- The new version becomes the rig's version. The controller compares each module's version with its own when the module connects and regularly after that, and updates any module on a different version, two at a time.
- A module that is recording is never updated. It waits until its session ends.
- If a module fails to update, the controller tries again two minutes later (three tries in all), then once an hour until it succeeds.

## Updating without internet

If the computer you use for the web page has no internet access, carry the release over by hand:

1. On any computer with internet access, go to the [releases page on GitHub](https://github.com/Kind-Wyllie-lab/saviour/releases), open the release you want, and download "Source code (zip)". Don't unzip it.
2. Copy the zip to the computer you use for the rig's web page (a USB stick is fine).
3. On the System page click "Update", then under "Or by hand" click "Update controller" and pick "Zip upload".
4. Drop the zip onto the box (or click to browse for it), then click "Install on controller".
5. Once the controller is back, the modules update themselves as above. "Deploy to modules" in the same panel pushes the update to every module straight away if you'd rather not wait.

## Updating from v0.12 or older

The update button arrived in v0.13, so a rig on v0.12 or older doesn't have it yet. Update it once by hand, as in [Updating without internet](#updating-without-internet) (or with "Git pull" if the controller has internet access). From then on the button is there.

## Modules on a different version

Modules normally sort themselves out, but the System page and the module list show when they haven't:

- **OLD BUILD** - the module runs a different version from the controller. It will be updated as soon as it isn't recording.
- **UPDATING** - the module is updating now.
- **PINNED** - the module has been told to stay on its current version (`update.pinned` in its config), so it is left alone. Remove the pin to let it follow the controller again.
- **NEEDS PACKAGES** - the new version needs system packages the module doesn't have yet. On the System page, click "Actions" on the controller's row, then "Run mend" (it runs on every module, not the controller).

The rig check counts any module on a different version as a fault, so you see it before starting a session.

## Going back to the previous version

If something is wrong after an update, go to the System page, click "Actions" on the controller's row, then "Revert last update". The controller goes back to the version it had before and restarts, and the modules then follow it back to that version by themselves.

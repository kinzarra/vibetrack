---
name: mobile-app-change
description: Make a change in an iOS, Android, React Native or Flutter app that respects platform conventions, screen sizes, offline and slow networks, permissions, the app lifecycle, low-end devices, accessibility and store policy. Use for "add a screen to the app", "fix this on Android", "change the mobile UI", "the app crashes on resume".
---

# Mobile app change

The result is a change that behaves correctly on both small and large devices, with a bad connection and after the system has paused or killed the app, verified on a simulator or emulator when one is available.

## 1. Read the app first

- Identify the stack and its versions: native iOS, native Android, React Native, Flutter or another cross-platform kit; the minimum supported OS versions; the target platforms (phone, tablet, both).
- Find how the app is organized: navigation, state management, networking and caching layer, storage, theming, localization, analytics, feature flags. Follow one existing screen of the same kind from entry to data.
- Find the commands for build, lint, unit tests and interface tests, and whether a simulator or emulator can be started in this environment.
- Check whether the change touches native code or configuration (manifest, property list, entitlements, build files, native modules). Those need a full rebuild and a closer review; say so in the report.

## 2. Platform conventions

- Use the platform's own components and patterns for navigation, back behaviour, sheets, dialogs, pickers, pull to refresh and system fonts. In a cross-platform app, follow what the app already does per platform.
- Android: the system back action works on every new screen and does what the user expects. iOS: the back swipe is not blocked.
- Touch targets at least 44 by 44 points on iOS and 48 by 48 density-independent pixels on Android.
- The right keyboard type, return key action and autofill hints for each input. The keyboard never covers the focused field or the submit button.
- Support light and dark appearance through the app's theme values, no hard-coded colours. Every user-visible string goes through the app's localization.

## 3. Screen sizes and safe areas

- Lay out with constraints and flexible sizes, not fixed coordinates. Check the smallest supported phone, a large phone and a tablet if supported, in portrait, and in landscape if the app allows rotation.
- Keep content inside the safe area: notch, camera cutout, rounded corners, home indicator, status and navigation bars, gesture areas.
- Check the largest system text size and the longest translation. Text wraps or scrolls; it is never cut or overlapped. Long content scrolls.

## 4. Network: offline, slow, failing

- Every request has a loading state, an empty state, an error state with a retry, and a timeout. No endless spinner.
- Test with no connection, a slow connection and a connection lost in the middle of a request. The app stays usable, shows cached data where it has any and does not lose the user's input.
- Writes are safe to retry: no duplicate submission on double tap or on automatic retry. Disable the button while the request runs.
- Paginate long lists. Cancel requests when the screen goes away. Do not assume the order in which responses arrive.

## 5. Permissions and privacy

- Ask for a permission at the moment it is needed, after explaining why, and never at launch without context. Declare the purpose text the platform requires.
- Handle every answer: granted, denied, denied permanently (offer the way to settings), limited access, revoked later.
- The feature degrades without the permission instead of blocking the app.
- Request the narrowest permission that works. Secrets go in the platform's secure storage. Nothing sensitive goes into logs, analytics, screenshots of the app switcher or backups.

## 6. Lifecycle and state

- The app can be paused, resumed, rotated or killed by the system at any moment. After each, the screen restores its state: scroll position, form input, the selected tab, the navigation stack.
- Test: background and return after a few seconds and after a long time; an incoming call or notification; rotation; a deep link or notification opening the screen when the app is cold and when it is warm.
- Release listeners, timers, sensors, location updates and subscriptions when the screen leaves. Check for leaks and for updates to screens that no longer exist.
- Background work goes through the platform's scheduling mechanisms and survives restrictions on background activity.

## 7. Performance on low-end devices

- No work on the main thread that blocks drawing: parsing, storage, image decoding and heavy computation run off it.
- Lists use the recycling list component, with stable keys and sized, cached images. Scroll stays smooth on an older device profile, with no visible dropped frames.
- Watch cold start time, memory, application size and battery use. Report any new dependency with its size cost.
- Avoid needless rebuilds and re-renders of large trees. Measure with the platform's profiler before and after when the change is on a hot path.

## 8. Accessibility

- Every interactive element has a label, a role and a state for the screen reader. Decorative images are hidden from it. Focus order follows reading order.
- Contrast at least 4.5 to 1 for body text. No information by colour alone. Respect the reduced motion setting. Walk the changed screen with the screen reader on, when a simulator is available.

## 9. Store-policy risks

Flag in the report, and do not decide alone: new permissions or background modes, new data collection or tracking, payments for digital goods outside the store's own billing, code downloaded and executed at run time, sign-in options, content for children, user-generated content without reporting and blocking, a change of the minimum OS version, new third-party kits.

## 10. Verify and report

- Run lint, unit tests and the build for every affected platform. When a simulator or emulator is available, run the app and walk the change on at least one small and one large device per platform, covering steps 3 to 6. Take screenshots.
- When none is available, say so plainly and list exactly what was not exercised on a device.

Report:
1. **What changed**, by platform, and whether native code or configuration was touched.
2. **Verified on**: devices or simulators, OS versions, and the scenarios walked (sizes, offline, lifecycle, permissions, screen reader), with screenshots.
3. **Checks run**: commands and results.
4. **Not verified** and the risk that leaves.
5. **Store-policy flags**, new permissions or dependencies, and follow-ups.

Rules: do not change signing, bundle identifiers, store configuration or release settings, and do not upload a build, unless the task says so. Do not commit or push unless the task says so. Never print signing keys or service credentials. When blocked, state exactly what is needed.

# Changelog

## 2026-12-01

### Frontend

- Redraw room previews, the selected floor plan, and analytics charts when their canvas width or pixel density changes. Release observers when switching views.
- Give high-capacity quiet rooms enough vertical space for every seat. Scale preview graphics to their available space and align pointer hitboxes with the canvas border.
- Expose the selected room to assistive technology and retain keyboard focus when changing seats.
- Cancel outdated view and activity requests when filters or tabs change, and when the user signs out.

### Booking and database

- Keep pending group reservations open for 15 minutes after the scheduled start. In-progress waitlist promotions get 15 minutes to confirm, up to the end of the slot.
- Enforce room capacity for group reservations and waitlist enrollment, including the host in the total.
- Add a partial index for pending expiry lookups. On the synthetic 100,375-booking fixture, the same 100 candidates were returned and median query time dropped from 11.462 ms to 0.090 ms. See results.json for the query plans.

### Verification

- Browser checks passed for a 64-seat room, keyboard and pointer selection, desktop-to-mobile resizing at 2x pixel density, stale request cancellation, and canvas observer cleanup.
- The integration suite passed for reservation concurrency, quota enforcement, invitation and waitlist transitions, rollback, and facilities administration.

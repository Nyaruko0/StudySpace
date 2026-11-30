/* Facilities Staff admin panel: add/edit/toggle rooms, check-in, no-show, force cancel, reset. */

let editingRoomId = null;

function renderAdmin(container, data) {
  container.replaceChildren();

  const form = document.createElement('form');
  form.className = 'admin-form';
  form.innerHTML = `
    <label class="field">Name<input name="name" type="text" required placeholder="Pine"></label>
    <label class="field">Zone<input name="zone" type="text" required placeholder="Library / L3"></label>
    <label class="field">Seats<input name="seats" type="number" min="1" max="64" value="6" style="width:72px"></label>
    <label class="field">Type<select name="room_type"><option value="group">Group</option><option value="quiet">Quiet</option></select></label>
    <div class="checks">
      <label><input name="has_whiteboard" type="checkbox" checked>Whiteboard</label>
      <label><input name="has_display" type="checkbox" checked>Display</label>
    </div>
    <button type="submit" class="primary">Add room</button>
  `;
  const typeSel = form.querySelector('select[name="room_type"]');
  const dispChk = form.querySelector('input[name="has_display"]');
  const seatsInp = form.querySelector('input[name="seats"]');
  typeSel.onchange = () => {
    dispChk.checked = typeSel.value === 'group';
    seatsInp.min = typeSel.value === 'group' ? '2' : '1';
  };
  form.onsubmit = async e => {
    e.preventDefault();
    const fd = new FormData(form);
    try {
      await api('/api/admin/rooms', 'POST', {
        name: fd.get('name'),
        zone: fd.get('zone'),
        seats: Number(fd.get('seats')),
        room_type: fd.get('room_type'),
        has_whiteboard: form.querySelector('input[name="has_whiteboard"]').checked,
        has_display: form.querySelector('input[name="has_display"]').checked
      });
      setStatus('Room added and scheduled.');
      await refresh();
    } catch (err) {
      setStatus(err.message, true);
    }
  };
  form.append(makeButton('Reset demo data', false, async () => {
    editingRoomId = null;
    await api('/api/admin/reset', 'POST');
    return 'Demo database reset to initial state.';
  }));
  container.append(form);

  const hRooms = document.createElement('h3');
  hRooms.textContent = 'Rooms';
  container.append(hRooms);
  for (const r of data.rooms) {
    const row = document.createElement('div');
    row.className = 'row';
    const info = document.createElement('div');
    info.className = 'row-info';
    const title = document.createElement('div');
    title.className = 'row-title';
    title.textContent = r.name;
    const meta = document.createElement('div');
    meta.className = 'row-meta';
    const equip = [];
    if (r.has_whiteboard) equip.push('whiteboard');
    if (r.has_display) equip.push('display');
    const equipTxt = equip.length ? ' · ' + equip.join(', ') : '';
    meta.textContent = `${r.zone} · ${r.seats} seats · ${r.room_type}${equipTxt} · ${r.is_active ? 'active' : 'maintenance'}`;
    info.append(title, meta);

    const actions = document.createElement('div');
    actions.className = 'row-actions';
    const planBtn = document.createElement('button');
    planBtn.type = 'button';
    planBtn.textContent = 'Plan';
    planBtn.onclick = () => {
      selectedRoom = { ...r, state: r.is_active ? 'available' : 'maintenance' };
      drawRoomPlan(selectedRoom);
    };
    actions.append(planBtn);

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.textContent = editingRoomId === r.id ? 'Close' : 'Edit';
    editBtn.onclick = () => {
      editingRoomId = editingRoomId === r.id ? null : r.id;
      renderAdmin(container, data);
    };
    actions.append(editBtn);

    actions.append(makeButton(r.is_active ? 'Disable' : 'Enable', false, async () => {
      const res = await api('/api/admin/rooms/' + r.id + '/toggle', 'POST');
      if (res.is_active === 0 && res.released_bookings > 0) {
        return `Room set to maintenance (${res.released_bookings} future booking(s) cancelled).`;
      }
      return 'Room status updated.';
    }));
    row.append(info, actions);
    container.append(row);

    if (editingRoomId === r.id) {
      const editForm = document.createElement('form');
      editForm.className = 'edit-panel';
      const minSeats = r.room_type === 'group' ? 2 : 1;
      editForm.innerHTML = `
        <label class="field">Name<input name="name" type="text" required></label>
        <label class="field">Zone<input name="zone" type="text" required></label>
        <label class="field">Seats (${r.room_type})<input name="seats" type="number" min="${minSeats}" max="64" style="width:76px" required></label>
        <div class="checks">
          <label><input name="has_whiteboard" type="checkbox">Whiteboard</label>
          <label><input name="has_display" type="checkbox">Display</label>
        </div>
        <button type="submit" class="primary">Save</button>
        <button type="button" class="cancel-edit">Cancel</button>
      `;
      editForm.querySelector('input[name="name"]').value = r.name;
      editForm.querySelector('input[name="zone"]').value = r.zone;
      editForm.querySelector('input[name="seats"]').value = String(r.seats);
      editForm.querySelector('input[name="has_whiteboard"]').checked = Boolean(r.has_whiteboard);
      editForm.querySelector('input[name="has_display"]').checked = Boolean(r.has_display);
      editForm.querySelector('.cancel-edit').onclick = () => {
        editingRoomId = null;
        renderAdmin(container, data);
      };
      editForm.onsubmit = async e => {
        e.preventDefault();
        const fd = new FormData(editForm);
        try {
          const res = await api('/api/admin/rooms/' + r.id + '/edit', 'POST', {
            name: fd.get('name'),
            zone: fd.get('zone'),
            seats: Number(fd.get('seats')),
            has_whiteboard: editForm.querySelector('input[name="has_whiteboard"]').checked,
            has_display: editForm.querySelector('input[name="has_display"]').checked
          });
          editingRoomId = null;
          setStatus(
            res.activated_pending > 0
              ? `Room updated (${res.activated_pending} pending group booking(s) now meet threshold and activated).`
              : 'Room settings updated.'
          );
          await refresh();
        } catch (err) {
          setStatus(err.message, true);
        }
      };
      container.append(editForm);
    }
  }

  const hBk = document.createElement('h3');
  hBk.textContent = 'Live & upcoming bookings (check-in / no-show during live hour; force cancel anytime)';
  container.append(hBk);
  if (!data.bookings.length) {
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = 'No upcoming bookings.';
    container.append(p);
    return;
  }
  for (const b of data.bookings) {
    const row = document.createElement('div');
    row.className = 'row';
    const info = document.createElement('div');
    info.className = 'row-info';
    const title = document.createElement('div');
    title.className = 'row-title';
    const seatPart = b.seat_no ? ' · Seat #' + b.seat_no : '';
    title.textContent = `${b.room_name}${seatPart}  ${fmtHour(b.hour, 1)}`;
    const meta = document.createElement('div');
    meta.className = 'row-meta';
    const liveTag = b.in_progress ? ' · In progress now' : ' · Scheduled';
    const matePart = b.co_bookers ? ' · Co-bookers: ' + b.co_bookers : '';
    meta.textContent = `${b.day} · ${b.student_name} (${b.student_no}) · ${b.status.replace('_', ' ')}${b.status === 'active' ? liveTag : ''}${matePart}`;
    info.append(title, meta);
    row.append(info);

    const btns = document.createElement('div');
    btns.className = 'row-actions';
    if (b.status === 'active' && b.in_progress) {
      btns.append(makeButton('Confirm check-in', true, async () => {
        await api('/api/checkin/' + b.id, 'POST');
        return 'Student checked in by staff.';
      }));
      btns.append(makeButton('Mark no-show', false, async () => {
        const res = await api('/api/no_show/' + b.id, 'POST');
        return res.promoted_student_id ? 'Marked no-show. Next waiter promoted.' : 'Marked no-show.';
      }));
    } else if (b.status === 'pending' || b.status === 'active') {
      btns.append(makeButton('Force cancel', false, async () => {
        const res = await api('/api/admin/bookings/' + b.id + '/cancel', 'POST');
        return res.promoted_student_id
          ? 'Booking force-cancelled. Next waiter promoted.'
          : 'Booking force-cancelled.';
      }));
    }
    if (btns.childNodes.length) row.append(btns);
    container.append(row);
  }
}

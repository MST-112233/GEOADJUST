# tracking.py
import csv
import io
import json
import os
from datetime import datetime
from flask import Blueprint, render_template, request, jsonify, make_response
from flask_socketio import emit, join_room, leave_room
from portal_auth import authenticate_room, registered_revision

tracking_bp = Blueprint('tracking', __name__, template_folder='templates')

# Use file-based storage for persistence
DATA_DIR = os.path.join(os.path.dirname(__file__), 'tracking_data')
os.makedirs(DATA_DIR, exist_ok=True)

def load_rooms():
    """Load room data from disk"""
    rooms_file = os.path.join(DATA_DIR, 'rooms.json')
    if os.path.exists(rooms_file):
        try:
            with open(rooms_file, 'r') as f:
                rooms = json.load(f)
                for room in rooms.values():
                    room.pop('password', None)
                    room['members'] = {}
                return rooms
        except:
            return {}
    return {}

def save_rooms(rooms):
    """Save room data to disk"""
    rooms_file = os.path.join(DATA_DIR, 'rooms.json')
    try:
        with open(rooms_file, 'w') as f:
            json.dump(rooms, f, default=str)
    except:
        pass

# Load existing rooms
ROOMS = load_rooms()

def init_socket_events(socketio):
    """Register SocketIO handlers for real-time tracking and chat."""

    @socketio.on('join_room_event')
    def handle_join(data):
        room_id = data.get('room_id')
        password = data.get('password')
        role = data.get('role')
        username = data.get('username', 'Anonymous')

        if not room_id or not password or not role:
            emit('error_response', {'message': 'Room ID, Password, and Role are required.'})
            return

        room_id = str(room_id).strip()
        credential = authenticate_room(room_id, password)
        if credential is None:
            emit('error_response', {'message': 'Access denied. Invalid, unregistered or disabled room.'})
            return

        previous = ROOMS.get(room_id)
        if previous is None or previous.get('credential_revision') != credential:
            if previous:
                # Revoke old sockets and do not expose history under changed credentials.
                for sid in list(previous.get('members', {})):
                    socketio.server.disconnect(sid, namespace='/')
            ROOMS[room_id] = {
                'credential_revision': credential,
                'chat': [],
                'locations': [],
                'members': {}
            }

        join_room(room_id)
        ROOMS[room_id]['members'][request.sid] = {
            'username': username,
            'role': role
        }

        # Save to disk
        save_rooms(ROOMS)

        # Send historic chat and current active locations to newly joined user
        emit('join_success', {
            'room_id': room_id,
            'role': role,
            'chat_history': ROOMS[room_id]['chat'],
            'locations_history': ROOMS[room_id]['locations'][-20:]  # Last 20 locations
        })

        # Announce arrival in chat
        sys_msg = {
            'sender': 'System',
            'role': 'System',
            'message': f"{username} ({role}) joined the room.",
            'timestamp': datetime.now().strftime("%H:%M:%S")
        }
        ROOMS[room_id]['chat'].append(sys_msg)
        emit('receive_message', sys_msg, to=room_id)
        save_rooms(ROOMS)

    @socketio.on('send_message')
    def handle_message(data):
        room_id = data.get('room_id')
        message = data.get('message')

        if room_id in ROOMS and request.sid in ROOMS[room_id]['members']:
            if not registered_revision(room_id) or ROOMS[room_id].get('credential_revision') != registered_revision(room_id):
                socketio.server.disconnect(request.sid, namespace='/')
                return
            user_info = ROOMS[room_id]['members'][request.sid]
            msg_data = {
                'sender': user_info['username'],
                'role': user_info['role'],
                'message': message,
                'timestamp': datetime.now().strftime("%H:%M:%S")
            }
            ROOMS[room_id]['chat'].append(msg_data)
            emit('receive_message', msg_data, to=room_id)
            save_rooms(ROOMS)

    @socketio.on('update_location')
    def handle_location(data):
        room_id = data.get('room_id')
        lat = data.get('lat')
        lng = data.get('lng')

        if room_id in ROOMS and request.sid in ROOMS[room_id]['members']:
            if not registered_revision(room_id) or ROOMS[room_id].get('credential_revision') != registered_revision(room_id):
                socketio.server.disconnect(request.sid, namespace='/')
                return
            user_info = ROOMS[room_id]['members'][request.sid]
            
            # Only Site Surveyors push location records
            if user_info['role'] == 'Site Surveyor':
                location_entry = {
                    'sid': request.sid,
                    'username': user_info['username'],
                    'lat': lat,
                    'lng': lng,
                    'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                }
                ROOMS[room_id]['locations'].append(location_entry)

                # Broadcast live position to all room subscribers
                emit('location_broadcast', location_entry, to=room_id)
                
                # Save less frequently for performance
                if len(ROOMS[room_id]['locations']) % 5 == 0:
                    save_rooms(ROOMS)

    @socketio.on('disconnect')
    def handle_disconnect():
        for room_id, room_data in ROOMS.items():
            if request.sid in room_data['members']:
                user_info = room_data['members'].pop(request.sid)
                leave_room(room_id)
                
                disc_msg = {
                    'sender': 'System',
                    'role': 'System',
                    'message': f"{user_info['username']} disconnected.",
                    'timestamp': datetime.now().strftime("%H:%M:%S")
                }
                room_data['chat'].append(disc_msg)
                emit('receive_message', disc_msg, to=room_id)
                emit('user_disconnected', {'sid': request.sid}, to=room_id)
                save_rooms(ROOMS)
                break


# HTTP Routes for Web Access & Downloads
@tracking_bp.route('/tracking')
def tracking_page():
    return render_template('tracking.html')


@tracking_bp.route('/download/locations/<room_id>', methods=['POST'])
def download_locations(room_id):
    req_password = request.form.get('password')
    role = request.form.get('role')

    # Security check: Only Control Center can download logs
    if role != 'Control Center':
        return jsonify({'error': 'Unauthorized access. Only Control Center can download records.'}), 403

    if room_id not in ROOMS or not authenticate_room(room_id, req_password) or ROOMS[room_id].get('credential_revision') != registered_revision(room_id):
        return jsonify({'error': 'Invalid Room ID or Password.'}), 400

    locations = ROOMS[room_id]['locations']
    
    # Generate CSV in-memory
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Timestamp', 'Surveyor Name', 'Latitude', 'Longitude'])

    for loc in locations:
        writer.writerow([loc['timestamp'], loc['username'], loc['lat'], loc['lng']])

    response = make_response(output.getvalue())
    response.headers["Content-Disposition"] = f"attachment; filename=Tracking_Locations_{room_id}.csv"
    response.headers["Content-type"] = "text/csv"
    return response


@tracking_bp.route('/download/chat/<room_id>', methods=['POST'])
def download_chat(room_id):
    req_password = request.form.get('password')
    role = request.form.get('role')

    if role != 'Control Center':
        return jsonify({'error': 'Unauthorized access. Only Control Center can download records.'}), 403

    if room_id not in ROOMS or not authenticate_room(room_id, req_password) or ROOMS[room_id].get('credential_revision') != registered_revision(room_id):
        return jsonify({'error': 'Invalid Room ID or Password.'}), 400

    chat_history = ROOMS[room_id]['chat']
    
    # Generate TXT in-memory
    output = io.StringIO()
    output.write(f"=== GEOADJUST CHAT LOGS FOR ROOM: {room_id} ===\n\n")

    for msg in chat_history:
        output.write(f"[{msg['timestamp']}] {msg['sender']} ({msg['role']}): {msg['message']}\n")

    response = make_response(output.getvalue())
    response.headers["Content-Disposition"] = f"attachment; filename=Tracking_Chat_{room_id}.txt"
    response.headers["Content-type"] = "text/plain"
    return response


@tracking_bp.route('/api/rooms', methods=['GET'])
def list_rooms():
    """API endpoint to list all active rooms"""
    return jsonify({
        'count': sum(1 for room_id,room in ROOMS.items() if room.get('credential_revision') == registered_revision(room_id) and registered_revision(room_id))
    })


@tracking_bp.route('/api/health', methods=['GET'])
def health_check():
    """Health check endpoint for Render.com"""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now().isoformat(),
        'rooms_count': len(ROOMS)
    })

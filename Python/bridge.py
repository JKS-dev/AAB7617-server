import paho.mqtt.client as mqtt
import json
import mysql.connector
import time

import firebase_admin
from firebase_admin import credentials
from firebase_admin import db

# Fetch the service account key JSON file contents
cred = credentials.Certificate('serviceAccountKey.json')

# Initialize the app with a service account, granting admin privileges
firebase_admin.initialize_app(cred, {
    'databaseURL': 'https://home-control-70d20-default-rtdb.asia-southeast1.firebasedatabase.app'
})
ref = db.reference('users/drOq8UC183cDUnfQXsUyud0aUk93/devices/Room1')

# MQTT Broker Configuration
BROKER = "localhost"  # Change to your broker address
PORT = 1883

# Database Configuration
DB_CONFIG = {
    "host": "localhost",
    "user": "jks",
    "password": "jks@1729",
    "database": "aab617",
#    "ssl_disabled": True  # Disable SSL if not needed
}

# Default switch count for new devices
DEFAULT_SWITCH_COUNT = 4  # Adjust as needed

# MQTT Topics
TOPIC_FETCH = "f/+"  # `f/{device_mac}`
TOPIC_SYNC = "s/+"  # `s/{device_index}`
TOPIC_UPDATE_SUB = "u/e/#"  # `u/e/{device_index}/{switch_id}`  
TOPIC_UPDATE_PUB = "u/d/#"  # `u/e/{device_index}/{switch_id}`
TOPIC_DB_UPDATE = "db/+"  # `db/{device_mac}`


# In-memory cache for devices active in the last 1 hour
device_cache = {}  # {device_index: {switch_id: state}}

# Persistent MySQL Connection
db_conn = None
db_cursor = None

###  Database Connection Function ###
def connect_db():
    global db_conn, db_cursor
    if db_conn is None or not db_conn.is_connected():
        try:
            db_conn = mysql.connector.connect(**DB_CONFIG)
            db_cursor = db_conn.cursor(dictionary=True)
            print("Connected to MySQL database.")
        except mysql.connector.Error as err:
            print(f"Database connection error: {err}")
            db_conn = None
            db_cursor = None

def close_db():
    global db_conn, db_cursor
    if db_cursor:
        db_cursor.close()
    if db_conn:
        db_conn.close()
    db_cursor = None
    db_conn = None

###  Ensure MySQL Connection is Alive Before Query ###
def ensure_db_connection():
    global db_conn
    if db_conn is None or not db_conn.is_connected():
        connect_db()
    else:
        db_conn.ping(reconnect=True)

def load_cache():
    global device_cache
    ensure_db_connection()

    print("\n Loading cache for active devices...")
    start_time = time.time()  # Measure execution time

    # Fetch only active devices (last 1 hour)
    db_cursor.execute("""
        SELECT s.device_index, s.switch_id, s.state
        FROM switches s
        JOIN devices d ON s.device_index = d.device_index
        WHERE d.last_active >= NOW() - INTERVAL 1 HOUR
    """)
    
    rows = db_cursor.fetchall()

    if not rows:
        print(" No active devices found. Removing all cached devices.")
        device_cache.clear()
        return

    # Convert fetched data into a dictionary for quick comparison
    new_cache = {}
    for row in rows:
        device_index = row["device_index"]
        switch_id = row["switch_id"]
        state = row["state"]

        if device_index not in new_cache:
            new_cache[device_index] = {}

        new_cache[device_index][switch_id] = state

    # Find differences: Added, Updated, or Removed Devices
    old_devices = set(device_cache.keys())
    new_devices = set(new_cache.keys())

    removed_devices = old_devices - new_devices
    added_devices = new_devices - old_devices
    common_devices = old_devices & new_devices

    # Remove inactive devices
    for device_index in removed_devices:
        print(f" Removing inactive device {device_index} from cache.")
        del device_cache[device_index]

    # Add new active devices
    for device_index in added_devices:
        device_cache[device_index] = new_cache[device_index]
        print(f" Added new active device {device_index} to cache.")

    # Update only changed switch states
    for device_index in common_devices:
        for switch_id, new_state in new_cache[device_index].items():
            if switch_id not in device_cache[device_index] or device_cache[device_index][switch_id] != new_state:
                device_cache[device_index][switch_id] = new_state
                print(f"Updated {device_index}, switch {switch_id} -> {new_state}")

    execution_time = time.time() - start_time
    print(f" Cache updated in {execution_time:.4f} seconds. Active devices: {len(device_cache)}")

###  Update Device Last Active Time ###
def update_last_active(device_index):
    ensure_db_connection()
    db_cursor.execute("UPDATE devices SET last_active = NOW() WHERE device_index = %s", (device_index,))
    db_conn.commit()

###  Handle Incoming MQTT Messages ###
def on_message(client, userdata, msg):
    topic = msg.topic
    payload = msg.payload.decode("utf-8")
    
    print(f"\n Received message on topic: {topic}")
    print(f" Payload: {payload}")

    try:
        if topic.startswith("f/"):  # Fetch request (Device Startup)
            handle_fetch_request(client, topic, payload)
        
        elif topic.startswith("s/"):  # Sync state request
            handle_sync_request(client, topic, payload)
        
        elif topic.startswith("u/"):  # Switch state update
            handle_switch_update(client, topic, payload)

    except Exception as e:
        print(f" Error: {e}")


###  Handle `fetch` (Device Startup Request) ###
def handle_fetch_request(client, topic, payload):
    device_mac = topic.split("/")[1]  # Extract MAC Address
    data = json.loads(payload)

    device_name = data.get("device_name", "Unknown")
    button_count = data.get("BUTTON_COUNT", "0")
    
    print(f" Fetch request from {device_mac} ({device_name}) containing {button_count} switches")
    ensure_db_connection()
    
    # Fetch device details
    db_cursor.execute("SELECT * FROM devices WHERE device_id = %s", (device_mac,))
    device = db_cursor.fetchone()

    if device is None:
        print(f" New Device Detected: {device_mac}, Registering...")

        # Insert new device
        db_cursor.execute("INSERT INTO devices (device_id, device_name, button_count, last_active ) VALUES (%s, %s, %s, NOW())", (device_mac, device_name, button_count))
        db_conn.commit()

        # Fetch new device ID
        db_cursor.execute("SELECT * FROM devices WHERE device_id = %s", (device_mac,))
        device = db_cursor.fetchone()
        device_index = device["device_index"]

        # Assign switch IDs
        switch_ids = []
        for i in range(button_count):
            switch_id = device_index * 100 + i + 1  # Generate switch ID
            switch_ids.append(switch_id)
            db_cursor.execute("INSERT INTO switches (device_index, switch_id, state, last_updated) VALUES (%s, %s, %s, NOW())",
                           (device_index, switch_id, 0))  # Default state 0
        
        db_conn.commit()
        print(f" Assigned Switch IDs: {switch_ids}")
        print(f" Responding Back With Device Data ...")

        # Fetch switch details
        db_cursor.execute("SELECT switch_id, state FROM switches WHERE device_index = %s", (device_index,))
        switches = db_cursor.fetchall()
        switch_ids = [s["switch_id"] for s in switches]
        switch_states = [s["state"] for s in switches]

        # Create response JSON
        response = {
        "device_index": device_index,
        "device_name": device_name,
        "switch_id": switch_ids,
        "switch_states": switch_states
        }
        
        response_topic = f"db/{device_mac}"
        client.publish(response_topic, json.dumps(response))
        print(f" Sent response to {response_topic}: {response}")
        update_last_active(device_index)  # Mark device as active

    else:
        device_index = device["device_index"]

        # Fetch switch details
        db_cursor.execute("SELECT switch_id, state FROM switches WHERE device_index = %s", (device_index,))
        switches = db_cursor.fetchall()
        switch_ids = [s["switch_id"] for s in switches]
        switch_states = [s["state"] for s in switches]

    # Create response JSON
    response = {
        "device_index": device_index,
        "device_name": device_name,
        "switch_id": switch_ids,
        "switch_states": switch_states
    }

    response_topic = f"db/{device_mac}"
    client.publish(response_topic, json.dumps(response))
    print(f" Sent response to {response_topic}: {response}")
    update_last_active(device_index)  # Mark device as active


###  Handle `sync` (Sync Request on Reconnect) ###
def handle_sync_request(client, topic, payload):
    device_index = topic.split("/")[1]  # Extract device_index
    data = json.loads(payload)
    
    print(f" Sync request from {device_index}: {data}")

    for switch_id, state in zip(data["switch_id"], data["switch_states"]):
        db_cursor.execute("UPDATE switches SET state = %s WHERE switch_id = %s", (state, switch_id))
        print(f" Updated switch {switch_id} to state {state}")

    db_conn.commit()



###  Handle `update` (Switch State Change) ###
def handle_switch_update(client, topic, payload):
    parts = topic.split("/")  # `u/e/{device_index}/{switch_id}`

    if len(parts) < 4:
        print("Invalid topic format, ignoring.")
        return

    try:
        device_index = int(parts[2])
        switch_id = int(parts[3])
        state = int(payload)  # Convert "0" or "1" to int
    except ValueError:
        print("Invalid data format, ignoring.")
        return

    if state not in (0, 1):
        print(f"Invalid state value {state}, ignoring update.")
        return

    # If the device is not in cache, load its data
    if device_index not in device_cache:
        print(f"Device {device_index} not in cache. Loading data...")
        load_cache()

    # Check if switch exists for the device
    if device_index in device_cache and switch_id in device_cache[device_index]:
        # Only update if state has changed
        if device_cache[device_index][switch_id] != state:
            print(f"Updating switch {switch_id} (Device {device_index}) to {state}")

            ensure_db_connection()
            db_cursor.execute("""
                UPDATE switches 
                SET state = %s, last_updated = NOW() 
                WHERE switch_id = %s AND device_index = %s
            """, (state, switch_id, device_index))
            db_conn.commit()

            # Update cache
            device_cache[device_index][switch_id] = state

            # Update last active time
            update_last_active(device_index)
            match switch_id:
                case 201:
                    ref.update({'Light1': state})
                case 202:
                    ref.update({'Light2': state})
                case 203:
                    ref.update({'Fan': state})
                case 204:
                    ref.update({'pcsocket1': state})
                case 205:
                    ref.update({'pcsocket2': state})

        else:
            print(f" No change in state for switch {switch_id}, ignoring.")
    else:
        print(f"Invalid switch ID {switch_id} for device {device_index}, ignoring.")


###  MQTT Setup ###
client = mqtt.Client()
client.on_message = on_message

client.connect(BROKER, PORT, 60)
client.subscribe([(TOPIC_FETCH, 0), (TOPIC_SYNC, 0), (TOPIC_UPDATE_SUB, 0)])

# Load cache initially for active devices
connect_db()
load_cache()

print(" MQTT Broker Running... Waiting for ESP32 messages.")
client.loop_forever()

# Close DB connection when the script exits
close_db()

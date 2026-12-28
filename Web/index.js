const express = require("express");
const http = require("http");
const socketIo = require("socket.io");
const mqtt = require("mqtt");
const mysql = require("mysql2");

// Express App Setup
const app = express();
const server = http.createServer(app);
const io = socketIo(server);
const PORT = 3000;
const HOST = '::'; // Allow access from any device


// Serve Static Files (HTML, CSS, JS)
app.use(express.static("public"));

// MySQL Connection
const db = mysql.createConnection({
  host: "localhost",
  user: "jks",
  password: "jks@1729",
  database: "aab617",
});

db.connect(err => {
  if (err) console.error("Database Error:", err);
  else console.log("Connected to MySQL");
});

// MQTT Setup
const mqttClient = mqtt.connect("mqtt://localhost");

mqttClient.on("connect", () => {
  console.log("Connected to MQTT Broker");
  mqttClient.subscribe(["s/+", "u/e/#"], err => {
    if (err) console.error("Subscription Error:", err);
  });
});

mqttClient.on("message", (topic, message) => {
  console.log(`MQTT Received [${topic}]: ${message}`);
  
  let payload = message.toString();

  if (topic.startsWith("s/") || topic.startsWith("u/e/")) {
    io.emit("mqtt_update", { topic, payload });
  }
});

// WebSocket Connection
io.on("connection", socket => {
  console.log("Client connected");

  socket.on("get_switch_states", () => {
    db.query("SELECT * FROM switches", (err, results) => {
      if (err) console.error("DB Query Error:", err);
      else socket.emit("switch_states", results);
    });
  });
socket.on("publish_mqtt", ({ topic, payload }) => {
    if (!/^u\/d\/\d+\/\d+$/.test(topic)) return;
    if (!["0", "1"].includes(payload)) return;

    mqttClient.publish(topic, payload, { qos: 1 }, err => {
        if (err) {
            console.error("MQTT Publish Error:", err);
            return;
        }

        console.log(`MQTT Published [${topic}]: ${payload}`);
    });
});
  socket.on("disconnect", () => {
    console.log("Client disconnected");
  });
});

// Start Server
server.listen(PORT,HOST, () => {
  console.log(`Server running at http://${HOST}:${PORT}`);
});


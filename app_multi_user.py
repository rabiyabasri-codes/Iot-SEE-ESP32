from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, session
from flask_socketio import SocketIO, emit, join_room, leave_room
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, FloatField, SelectMultipleField, SubmitField, BooleanField
from wtforms.validators import DataRequired, Email, Length, NumberRange
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timedelta
import requests
import json
import time
import threading
import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'your-secret-key-change-this')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///iot_stock_monitor.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Initialize extensions
db = SQLAlchemy(app)
socketio = SocketIO(app, cors_allowed_origins="*")
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access this page.'

# CoinGecko API configuration
COINGECKO_API_URL = "https://api.coingecko.com/api/v3"

# Database Models
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(120), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime)
    
    # User settings
    threshold = db.Column(db.Float, default=5.0)
    selected_coins = db.Column(db.Text)  # JSON string
    invested_coins = db.Column(db.Text)  # JSON string
    
    # Personalized output settings
    enable_led = db.Column(db.Boolean, default=True)
    enable_buzzer = db.Column(db.Boolean, default=True)
    led_brightness = db.Column(db.Integer, default=100)  # 0-100%
    buzzer_volume = db.Column(db.Integer, default=50)  # 0-100%
    buzzer_duration = db.Column(db.Integer, default=2000)  # milliseconds
    led_blink_speed = db.Column(db.Integer, default=500)  # milliseconds
    
    # ESP32 connection
    esp32_connected = db.Column(db.Boolean, default=False)
    esp32_last_seen = db.Column(db.DateTime)
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    
    def get_selected_coins(self):
        if self.selected_coins:
            return json.loads(self.selected_coins)
        return []
    
    def set_selected_coins(self, coins):
        self.selected_coins = json.dumps(coins)
    
    def get_invested_coins(self):
        if self.invested_coins:
            return json.loads(self.invested_coins)
        return []
    
    def set_invested_coins(self, coins):
        self.invested_coins = json.dumps(coins)

class MarketData(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    coin_id = db.Column(db.String(50), nullable=False)
    price = db.Column(db.Float, nullable=False)
    change_24h = db.Column(db.Float, nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

class UserActivity(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    activity_type = db.Column(db.String(50), nullable=False)  # login, logout, settings_change, etc.
    description = db.Column(db.Text)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    ip_address = db.Column(db.String(45))

# Forms
class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired()])
    password = PasswordField('Password', validators=[DataRequired()])
    remember_me = BooleanField('Remember Me')
    submit = SubmitField('Sign In')

class RegisterForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=4, max=20)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=6)])
    password2 = PasswordField('Repeat Password', validators=[DataRequired()])
    submit = SubmitField('Register')
    
    def validate_username(self, username):
        user = User.query.filter_by(username=username.data).first()
        if user is not None:
            raise ValidationError('Please use a different username.')
    
    def validate_email(self, email):
        user = User.query.filter_by(email=email.data).first()
        if user is not None:
            raise ValidationError('Please use a different email address.')

class SettingsForm(FlaskForm):
    threshold = FloatField('Threshold (%)', validators=[DataRequired(), NumberRange(min=0.1, max=100)])
    selected_coins = SelectMultipleField('Select Cryptocurrencies', choices=[])
    invested_coins = SelectMultipleField('Invested Coins (Blue LED)', choices=[])
    
    # Personalized output settings
    enable_led = BooleanField('Enable LED Output')
    enable_buzzer = BooleanField('Enable Buzzer Output')
    led_brightness = FloatField('LED Brightness (%)', validators=[NumberRange(min=0, max=100)])
    buzzer_volume = FloatField('Buzzer Volume (%)', validators=[NumberRange(min=0, max=100)])
    buzzer_duration = FloatField('Buzzer Duration (ms)', validators=[NumberRange(min=100, max=10000)])
    led_blink_speed = FloatField('LED Blink Speed (ms)', validators=[NumberRange(min=100, max=2000)])
    
    submit = SubmitField('Save Settings')

# Global variables for market monitoring
market_monitors = {}  # user_id -> MarketMonitor instance
available_coins = []

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

class MarketMonitor:
    def __init__(self, user_id):
        self.user_id = user_id
        self.running = False
        self.thread = None
        self.user = User.query.get(user_id)
    
    def start_monitoring(self):
        if not self.running and self.user:
            self.running = True
            self.thread = threading.Thread(target=self._monitor_loop)
            self.thread.daemon = True
            self.thread.start()
    
    def stop_monitoring(self):
        self.running = False
    
    def _monitor_loop(self):
        while self.running:
            try:
                self._fetch_market_data()
                self._analyze_and_send_signals()
                time.sleep(10)  # Update every 10 seconds
            except Exception as e:
                print(f"Error in monitoring loop for user {self.user_id}: {e}")
                time.sleep(30)
    
    def _fetch_market_data(self):
        if not self.user or not self.user.get_selected_coins():
            return
        
        try:
            coin_ids = ','.join(self.user.get_selected_coins())
            url = f"{COINGECKO_API_URL}/simple/price"
            params = {
                'ids': coin_ids,
                'vs_currencies': 'usd',
                'include_24hr_change': 'true'
            }
            
            response = requests.get(url, params=params, timeout=10)
            if response.status_code == 200:
                market_data = response.json()
                
                # Store in database
                for coin_id, data in market_data.items():
                    market_record = MarketData(
                        coin_id=coin_id,
                        price=data['usd'],
                        change_24h=data.get('usd_24h_change', 0)
                    )
                    db.session.add(market_record)
                
                db.session.commit()
                print(f"Market data updated for user {self.user_id}: {market_data}")
            else:
                print(f"API request failed: {response.status_code}")
                
        except Exception as e:
            print(f"Error fetching market data for user {self.user_id}: {e}")
    
    def _analyze_and_send_signals(self):
        if not self.user:
            return
        
        selected_coins = self.user.get_selected_coins()
        invested_coins = self.user.get_invested_coins()
        threshold = self.user.threshold
        
        if not selected_coins:
            return
        
        # Only send signals if ESP32 is connected
        if not self.user.esp32_connected:
            print(f"ESP32 not connected for user {self.user.username} - skipping signal analysis")
            return
        
        signals = {}
        
        # Get latest market data
        latest_data = {}
        for coin in selected_coins:
            latest = MarketData.query.filter_by(coin_id=coin).order_by(MarketData.timestamp.desc()).first()
            if latest:
                latest_data[coin] = {
                    'price': latest.price,
                    'change_24h': latest.change_24h
                }
        
        for coin in selected_coins:
            if coin in latest_data:
                data = latest_data[coin]
                price_change_24h = data['change_24h']
                
                # Determine LED color based on logic
                if coin in invested_coins:
                    led_color = 'blue'
                    signal = 'invested'
                elif price_change_24h > threshold:
                    led_color = 'green'
                    signal = 'up'
                elif price_change_24h < -threshold:
                    led_color = 'red'
                    signal = 'down'
                else:
                    led_color = 'off'
                    signal = 'neutral'
                
                signals[coin] = {
                    'price': data['price'],
                    'change_24h': price_change_24h,
                    'led_color': led_color,
                    'signal': signal,
                    'timestamp': datetime.utcnow().isoformat(),
                    'user_settings': {
                        'enable_led': self.user.enable_led,
                        'enable_buzzer': self.user.enable_buzzer,
                        'led_brightness': self.user.led_brightness,
                        'buzzer_volume': self.user.buzzer_volume,
                        'buzzer_duration': self.user.buzzer_duration,
                        'led_blink_speed': self.user.led_blink_speed
                    }
                }
        
        # Send signals to user's room
        socketio.emit('market_update', {
            'signals': signals,
            'user_id': self.user_id
        }, room=f'user_{self.user_id}')
        
        # Send to ESP32 if connected
        if self.user.esp32_connected:
            self._send_to_esp32(signals)
    
    def _send_to_esp32(self, signals):
        # Send market signals to ESP32
        esp32_message = {
            'type': 'market_update',
            'signals': signals,
            'user_settings': {
                'enable_led': self.user.enable_led,
                'enable_buzzer': self.user.enable_buzzer,
                'led_brightness': self.user.led_brightness,
                'buzzer_volume': self.user.buzzer_volume,
                'buzzer_duration': self.user.buzzer_duration,
                'led_blink_speed': self.user.led_blink_speed
            }
        }
        
        # Send to ESP32 via WebSocket
        socketio.emit('esp32_command', esp32_message, room=f'user_{self.user_id}')
        print(f"Sending to ESP32 for user {self.user_id}: {esp32_message}")
    
    def send_personalized_settings(self):
        """Send current personalized settings to ESP32"""
        if self.user.esp32_connected:
            settings_message = {
                'type': 'user_settings',
                'user_settings': {
                    'enable_led': self.user.enable_led,
                    'enable_buzzer': self.user.enable_buzzer,
                    'led_brightness': self.user.led_brightness,
                    'buzzer_volume': self.user.buzzer_volume,
                    'buzzer_duration': self.user.buzzer_duration,
                    'led_blink_speed': self.user.led_blink_speed
                }
            }
            
            socketio.emit('esp32_command', settings_message, room=f'user_{self.user_id}')
            print(f"Sent personalized settings to ESP32 for user {self.user_id}: {settings_message}")

# Routes
@app.route('/')
def index():
    if current_user.is_authenticated:
        if current_user.is_admin:
            return redirect(url_for('admin'))
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        if user and user.check_password(form.password.data):
            login_user(user, remember=form.remember_me.data)
            user.last_login = datetime.utcnow()
            db.session.commit()
            
            # Log activity
            activity = UserActivity(
                user_id=user.id,
                activity_type='login',
                description=f'User {user.username} logged in',
                ip_address=request.remote_addr
            )
            db.session.add(activity)
            db.session.commit()
            
            flash('Login successful!', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('Invalid username or password', 'error')
    
    return render_template('login.html', form=form)

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if current_user.is_authenticated and current_user.is_admin:
        return redirect(url_for('admin'))
    
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        if user and user.check_password(form.password.data) and user.is_admin:
            login_user(user, remember=form.remember_me.data)
            user.last_login = datetime.utcnow()
            db.session.commit()
            
            # Log admin login activity
            activity = UserActivity(
                user_id=user.id,
                activity_type='admin_login',
                description=f'Admin {user.username} logged in',
                ip_address=request.remote_addr
            )
            db.session.add(activity)
            db.session.commit()
            
            flash('Admin login successful!', 'success')
            return redirect(url_for('admin'))
        else:
            flash('Invalid admin credentials', 'error')
    
    return render_template('admin_login.html', form=form)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    
    form = RegisterForm()
    if form.validate_on_submit():
        if form.password.data != form.password2.data:
            flash('Passwords do not match', 'error')
            return render_template('register.html', form=form)
        
        user = User(
            username=form.username.data,
            email=form.email.data
        )
        user.set_password(form.password.data)
        
        db.session.add(user)
        db.session.commit()
        
        # Log activity
        activity = UserActivity(
            user_id=user.id,
            activity_type='register',
            description=f'New user {user.username} registered',
            ip_address=request.remote_addr
        )
        db.session.add(activity)
        db.session.commit()
        
        flash('Registration successful! Please log in.', 'success')
        return redirect(url_for('login'))
    
    return render_template('register.html', form=form)

@app.route('/logout')
@login_required
def logout():
    # Log activity
    activity = UserActivity(
        user_id=current_user.id,
        activity_type='logout',
        description=f'User {current_user.username} logged out',
        ip_address=request.remote_addr
    )
    db.session.add(activity)
    db.session.commit()
    
    # Stop monitoring
    if current_user.id in market_monitors:
        market_monitors[current_user.id].stop_monitoring()
        del market_monitors[current_user.id]
    
    username = current_user.username
    is_admin = current_user.is_admin
    
    logout_user()
    
    if is_admin:
        flash(f'Admin {username} has been logged out successfully.', 'info')
        return redirect(url_for('admin_login'))
    else:
        flash(f'User {username} has been logged out successfully.', 'info')
        return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html', user=current_user)

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    form = SettingsForm()
    
    # Populate coin choices
    form.selected_coins.choices = [(coin['id'], f"{coin['name']} ({coin['symbol']})") for coin in available_coins]
    form.invested_coins.choices = [(coin['id'], f"{coin['name']} ({coin['symbol']})") for coin in available_coins]
    
    if form.validate_on_submit():
        current_user.threshold = form.threshold.data
        current_user.set_selected_coins(form.selected_coins.data)
        current_user.set_invested_coins(form.invested_coins.data)
        
        # Update personalized output settings
        current_user.enable_led = form.enable_led.data
        current_user.enable_buzzer = form.enable_buzzer.data
        current_user.led_brightness = form.led_brightness.data
        current_user.buzzer_volume = form.buzzer_volume.data
        current_user.buzzer_duration = form.buzzer_duration.data
        current_user.led_blink_speed = form.led_blink_speed.data
        
        db.session.commit()
        
        # Log activity
        activity = UserActivity(
            user_id=current_user.id,
            activity_type='settings_change',
            description=f'User {current_user.username} updated settings',
            ip_address=request.remote_addr
        )
        db.session.add(activity)
        db.session.commit()
        
        # Start/restart monitoring
        if current_user.id in market_monitors:
            market_monitors[current_user.id].stop_monitoring()
        
        if form.selected_coins.data:
            market_monitors[current_user.id] = MarketMonitor(current_user.id)
            market_monitors[current_user.id].start_monitoring()
        
        # Send personalized settings to ESP32 if connected
        if current_user.esp32_connected and current_user.id in market_monitors:
            market_monitors[current_user.id].send_personalized_settings()
        
        flash('Settings saved successfully!', 'success')
        return redirect(url_for('dashboard'))
    
    # Pre-populate form with current values
    form.threshold.data = current_user.threshold
    form.selected_coins.data = current_user.get_selected_coins()
    form.invested_coins.data = current_user.get_invested_coins()
    
    # Pre-populate personalized settings
    form.enable_led.data = current_user.enable_led
    form.enable_buzzer.data = current_user.enable_buzzer
    form.led_brightness.data = current_user.led_brightness
    form.buzzer_volume.data = current_user.buzzer_volume
    form.buzzer_duration.data = current_user.buzzer_duration
    form.led_blink_speed.data = current_user.led_blink_speed
    
    return render_template('settings.html', form=form)

@app.route('/admin')
@login_required
def admin():
    if not current_user.is_admin:
        flash('Access denied. Admin privileges required.', 'error')
        return redirect(url_for('dashboard'))
    
    users = User.query.all()
    activities = UserActivity.query.order_by(UserActivity.timestamp.desc()).limit(50).all()
    market_data = MarketData.query.order_by(MarketData.timestamp.desc()).limit(20).all()
    
    return render_template('admin.html', users=users, activities=activities, market_data=market_data)

# API Routes
@app.route('/api/coins')
def get_available_coins():
    global available_coins
    try:
        url = f"{COINGECKO_API_URL}/coins/markets"
        params = {
            'vs_currency': 'usd',
            'order': 'market_cap_desc',
            'per_page': 50,
            'page': 1
        }
        
        response = requests.get(url, params=params, timeout=10)
        if response.status_code == 200:
            coins = response.json()
            available_coins = [{
                'id': coin['id'],
                'name': coin['name'],
                'symbol': coin['symbol'].upper(),
                'current_price': coin['current_price']
            } for coin in coins]
            return jsonify(available_coins)
        else:
            return jsonify([])
    except Exception as e:
        print(f"Error fetching coins: {e}")
        return jsonify([])

@app.route('/api/update_esp32_settings', methods=['POST'])
@login_required
def update_esp32_settings():
    """Update ESP32 settings in real-time"""
    try:
        data = request.json
        
        # Update user settings in database
        current_user.enable_led = data.get('enable_led', current_user.enable_led)
        current_user.enable_buzzer = data.get('enable_buzzer', current_user.enable_buzzer)
        current_user.led_brightness = float(data.get('led_brightness', current_user.led_brightness))
        current_user.buzzer_volume = float(data.get('buzzer_volume', current_user.buzzer_volume))
        current_user.buzzer_duration = float(data.get('buzzer_duration', current_user.buzzer_duration))
        current_user.led_blink_speed = float(data.get('led_blink_speed', current_user.led_blink_speed))
        
        db.session.commit()
        
        # Send settings to ESP32 if connected
        if current_user.esp32_connected and current_user.id in market_monitors:
            market_monitors[current_user.id].send_personalized_settings()
            print(f"Real-time settings update sent to ESP32 for user {current_user.username}")
        
        return jsonify({'success': True, 'message': 'Settings updated and sent to ESP32'})
        
    except Exception as e:
        print(f"Error updating ESP32 settings: {e}")
        return jsonify({'success': False, 'error': str(e)})

# WebSocket Events
@socketio.on('connect')
def handle_connect():
    if current_user.is_authenticated:
        join_room(f'user_{current_user.id}')
        emit('connected', {'status': 'Connected to server', 'user_id': current_user.id})
        print(f'User {current_user.username} connected')

@socketio.on('disconnect')
def handle_disconnect():
    if current_user.is_authenticated:
        leave_room(f'user_{current_user.id}')
        print(f'User {current_user.username} disconnected')

@socketio.on('esp32_connect')
def handle_esp32_connect():
    if current_user.is_authenticated:
        current_user.esp32_connected = True
        current_user.esp32_last_seen = datetime.utcnow()
        db.session.commit()
        
        emit('esp32_status', {'connected': True}, room=f'user_{current_user.id}')
        print(f'ESP32 connected for user {current_user.username}')

@socketio.on('esp32_disconnect')
def handle_esp32_disconnect():
    if current_user.is_authenticated:
        current_user.esp32_connected = False
        db.session.commit()
        
        emit('esp32_status', {'connected': False}, room=f'user_{current_user.id}')
        print(f'ESP32 disconnected for user {current_user.username}')

@socketio.on('check_esp32_connection')
def handle_check_esp32_connection():
    if current_user.is_authenticated:
        # Send current ESP32 status
        emit('esp32_status', {'connected': current_user.esp32_connected}, room=f'user_{current_user.id}')
        print(f'ESP32 connection check requested by user {current_user.username}')

# Initialize database and create admin user
def init_db():
    with app.app_context():
        db.create_all()
        
        # Create admin user if it doesn't exist
        admin = User.query.filter_by(username='admin').first()
        if not admin:
            admin = User(
                username='admin',
                email='admin@iotstockmonitor.com',
                is_admin=True
            )
            admin.set_password('admin123')  # Change this in production!
            db.session.add(admin)
            db.session.commit()
            print("Admin user created: username='admin', password='admin123'")

if __name__ == '__main__':
    init_db()
    print("Starting Multi-User IoT Stock Monitor Application...")
    print("Access the application at: http://localhost:5000")
    print("Admin login: username='admin', password='admin123'")
    socketio.run(app, debug=True, host='0.0.0.0', port=5000)

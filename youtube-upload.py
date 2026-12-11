#!/usr/bin/env python3

# This script uploads a video to YouTube using the YouTube Data API v3.
# It uses OAuth 2.0 for authentication, adapted for headless systems.
# Supports resumable uploads, video metadata, thumbnail uploads, and playlist addition.
# Automatically refreshes tokens to prevent manual re-authentication.
# Exits with non-zero status code on critical upload errors (e.g., 400 uploadLimitExceeded).
# Validates configuration file paths and exits with meaningful errors if invalid.
# @version 1.4.1, 2026-09-06
# @version 1.4.2, 2026-12-11   first authorization with the loopback redirect instead of the deprecated OOB flow

import configparser
import http.client
import httplib2
import json
import os
import random
import sys
import time
import logging
import threading
import queue
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone

from googleapiclient.discovery import build  # Build API client
from googleapiclient.errors import HttpError  # Handle API errors
from googleapiclient.http import MediaFileUpload  # Handle file uploads
from google_auth_oauthlib.flow import InstalledAppFlow  # OAuth flow for authentication
from google.auth.exceptions import RefreshError  # Handle token refresh errors
from google.auth.transport.requests import Request  # HTTP request for token refresh
from google.oauth2.credentials import Credentials  # Manage OAuth credentials
import urllib.error  # Handle URL-related errors

# Load configuration from config.cfg
config_file_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'config.cfg')  # Path to config file
try:
    config = configparser.ConfigParser()  # Initialize config parser
    config.read(config_file_path)  # Read config file
    if not config.sections():  # Check if config file is empty or invalid
        raise configparser.Error("Config file is empty or malformed")
except (configparser.Error, OSError, PermissionError) as e:
    print(f"Error: Failed to read configuration file '{config_file_path}': {e}")
    sys.exit(1)  # Exit with non-zero status code

# Authentication settings
try:
    CLIENT_SECRETS_FILE = os.path.abspath(config.get('authentication', 'client_secrets_file'))  # Path to client_secrets.json
    OAUTH2_STORAGE_FILE = os.path.abspath(config.get('authentication', 'oauth2_storage_file', fallback='/opt/Python Scripts/youtube-upload/youtube_oauth2_store.json'))  # Path to token storage
    FORCE_TOKEN_REFRESH_DAYS = config.getint('authentication', 'force_token_refresh_days', fallback=7)  # Days before forcing token refresh
except configparser.NoSectionError as e:
    print(f"Error: Missing [authentication] section in config file: {e}")
    sys.exit(1)
except configparser.NoOptionError as e:
    print(f"Error: Missing required option in [authentication] section: {e}")
    sys.exit(1)

# Upload settings
try:
    MAX_RETRIES = config.getint('upload_settings', 'MAX_RETRIES', fallback=3)  # Max retries for uploads and token refresh
except configparser.NoSectionError as e:
    print(f"Error: Missing [upload_settings] section in config file: {e}")
    sys.exit(1)

# Logging settings
try:
    LOG_FILE = config.get('logging', 'log_file', fallback='/opt/youtube-upload/youtube_upload.log')  # Path to log file
    LOG_LEVEL = config.get('logging', 'log_level', fallback='INFO').upper()  # Log level (e.g., INFO, DEBUG)
except configparser.NoSectionError as e:
    print(f"Error: Missing [logging] section in config file: {e}")
    sys.exit(1)

# Mail settings
try:
    MAIL_ENABLED = config.getboolean('mail', 'enabled', fallback=False)  # Enable/disable email notifications
    SMTP_SERVER = config.get('mail', 'smtp_server', fallback='smtp.gmail.com')  # SMTP server address
    SMTP_PORT = config.getint('mail', 'smtp_port', fallback=587)  # SMTP server port
    USE_TLS = config.getboolean('mail', 'use_tls', fallback=True)  # Enable TLS encryption
    SMTP_USERNAME = config.get('mail', 'smtp_username', fallback='')  # SMTP username
    SMTP_PASSWORD = config.get('mail', 'smtp_password', fallback='')  # SMTP password
    FROM_EMAIL = config.get('mail', 'from_email', fallback='')  # Sender email address
    TO_EMAIL = config.get('mail', 'to_email', fallback='')  # Recipient email address
    SUBJECT_PREFIX = config.get('mail', 'subject_prefix', fallback='[YouTube Upload]')  # Email subject prefix
except configparser.NoSectionError:
    # Mail section is optional, use defaults
    MAIL_ENABLED = False
    SMTP_SERVER = 'smtp.gmail.com'
    SMTP_PORT = 587
    USE_TLS = True
    SMTP_USERNAME = ''
    SMTP_PASSWORD = ''
    FROM_EMAIL = ''
    TO_EMAIL = ''
    SUBJECT_PREFIX = '[YouTube Upload]'

# Map string log levels to logging module constants
LOG_LEVELS = {
    'DEBUG': logging.DEBUG,
    'INFO': logging.INFO,
    'WARNING': logging.WARNING,
    'ERROR': logging.ERROR,
    'CRITICAL': logging.CRITICAL
}

# Configure logging
try:
    logging.basicConfig(
        level=LOG_LEVELS.get(LOG_LEVEL, logging.INFO),  # Set log level
        format='%(asctime)s - %(levelname)s - %(message)s',  # Log format
        handlers=[
            logging.FileHandler(LOG_FILE),  # Log to file
            logging.StreamHandler()  # Log to console
        ]
    )
except (OSError, PermissionError) as e:
    print(f"Error: Cannot configure logging to '{LOG_FILE}': {e}")
    sys.exit(1)  # Exit with non-zero status code
logger = logging.getLogger(__name__)  # Initialize logger

def send_email(subject, body, to_email_override=None):
    """Send an email notification using SMTP."""
    if not MAIL_ENABLED:
        logger.debug("Email notifications are disabled in configuration.")
        return
    
    # Use override email if provided, otherwise use config email
    recipient_email = to_email_override if to_email_override else TO_EMAIL
    
    if not recipient_email or not FROM_EMAIL or not SMTP_USERNAME or not SMTP_PASSWORD:
        logger.warning("Email notification skipped: Missing required email configuration (from_email, to_email, smtp_username, or smtp_password).")
        return
    
    try:
        # Create message
        msg = MIMEMultipart()
        msg['From'] = FROM_EMAIL
        msg['To'] = recipient_email
        msg['Subject'] = f"{SUBJECT_PREFIX} {subject}"
        
        # Attach body
        msg.attach(MIMEText(body, 'plain'))
        
        # Connect to SMTP server and send email
        logger.info(f"Connecting to SMTP server {SMTP_SERVER}:{SMTP_PORT}...")
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            if USE_TLS:
                server.starttls()  # Enable TLS encryption
            
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            text = msg.as_string()
            # Strip whitespace from recipient emails to handle "email1, email2" format
            recipients = [email.strip() for email in recipient_email.split(',')]
            server.sendmail(FROM_EMAIL, recipients, text)
        
        logger.info(f"Email notification sent successfully to {recipient_email}")
    except smtplib.SMTPAuthenticationError as e:
        logger.error(f"SMTP authentication failed: {e}")
    except smtplib.SMTPException as e:
        logger.error(f"SMTP error occurred while sending email: {e}")
    except Exception as e:
        logger.error(f"Unexpected error sending email: {e}")

# HTTP settings
httplib2.RETRIES = 1  # Set HTTP retries to 1
RETRIABLE_STATUS_CODES = [500, 502, 503, 504]  # HTTP status codes to retry
RETRIABLE_EXCEPTIONS = (
    httplib2.HttpLib2Error, IOError, http.client.NotConnected,
    http.client.IncompleteRead, http.client.ImproperConnectionState,
    http.client.CannotSendRequest, http.client.CannotSendHeader,
    http.client.ResponseNotReady, http.client.BadStatusLine
)  # Exceptions to retry

# OAuth 2.0 and API settings
# Loopback authorization (first login on a headless system via SSH tunnel)
try:
    AUTH_PORT = config.getint('authentication', 'auth_port', fallback=8080)
    AUTH_TIMEOUT_SECONDS = config.getint('authentication', 'auth_timeout_seconds', fallback=600)
except ValueError as e:
    print(f"Error: Invalid value in [authentication] of '{config_file_path}': {e}")
    sys.exit(1)
if not 1 <= AUTH_PORT <= 65535:
    print(f"Error: auth_port must be between 1 and 65535, is {AUTH_PORT}.")
    sys.exit(1)

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube"]  # OAuth scopes
YOUTUBE_API_SERVICE_NAME = "youtube"  # YouTube API service name
YOUTUBE_API_VERSION = "v3"  # YouTube API version

# Error message for missing client_secrets.json
MISSING_CLIENT_SECRETS_MESSAGE = """
WARNING: Please configure OAuth 2.0

To make this sample run you will need to populate the client_secrets.json file
found at:

   %s

with information from the API Console
https://console.cloud.google.com/

For more information about the client_secrets.json file format, please visit:
https://developers.google.com/api-client-library/python/guide/aaa_client_secrets
""" % os.path.abspath(os.path.join(os.path.dirname(__file__), CLIENT_SECRETS_FILE))

def check_files():
    """Check if required files and directories exist and are accessible."""
    # Validate client_secrets_file
    if not os.path.exists(CLIENT_SECRETS_FILE):
        logger.error(f"Client secrets file '{CLIENT_SECRETS_FILE}' does not exist.")
        print(MISSING_CLIENT_SECRETS_MESSAGE)
        sys.exit(1)  # Exit with non-zero status code
    if not os.path.isfile(CLIENT_SECRETS_FILE):
        logger.error(f"Path '{CLIENT_SECRETS_FILE}' is not a valid file.")
        sys.exit(1)  # Exit with non-zero status code

    # Validate oauth2_storage_file directory
    oauth2_dir = os.path.dirname(OAUTH2_STORAGE_FILE)
    if not os.path.exists(oauth2_dir):
        logger.error(f"Directory for OAuth storage file '{oauth2_dir}' does not exist.")
        sys.exit(1)  # Exit with non-zero status code
    if not os.access(oauth2_dir, os.W_OK):
        logger.error(f"Directory for OAuth storage file '{oauth2_dir}' is not writable.")
        sys.exit(1)  # Exit with non-zero status code

    # Validate log_file directory
    log_dir = os.path.dirname(LOG_FILE)
    if not os.path.exists(log_dir):
        logger.error(f"Directory for log file '{log_dir}' does not exist.")
        sys.exit(1)  # Exit with non-zero status code
    if not os.access(log_dir, os.W_OK):
        logger.error(f"Directory for log file '{log_dir}' is not writable.")
        sys.exit(1)  # Exit with non-zero status code

def load_tokens():
    """Load OAuth tokens from file or return None if not found."""
    if os.path.exists(OAUTH2_STORAGE_FILE):  # Check if token file exists
        try:
            with open(OAUTH2_STORAGE_FILE, "r") as f:
                logger.info(f"Loading tokens from {OAUTH2_STORAGE_FILE}")
                return json.load(f)  # Read token JSON
        except (OSError, json.JSONDecodeError) as e:
            logger.error(f"Failed to load OAuth tokens from '{OAUTH2_STORAGE_FILE}': {e}")
            os.remove(OAUTH2_STORAGE_FILE) if os.path.exists(OAUTH2_STORAGE_FILE) else None
            return None
    logger.warning(f"No token file found at {OAUTH2_STORAGE_FILE}, new authentication required.")
    return None

def save_tokens(credentials):
    """Save OAuth tokens to file."""
    tokens = {  # Construct token dictionary
        "access_token": credentials.token,
        "refresh_token": credentials.refresh_token,
        "client_id": credentials.client_id,
        "client_secret": credentials.client_secret,
        "token_uri": credentials.token_uri,
        "scopes": credentials.scopes,
        "expiry": credentials.expiry.isoformat() if credentials.expiry else None
    }
    try:
        with open(OAUTH2_STORAGE_FILE, "w") as f:  # Write tokens to file
            json.dump(tokens, f)
        os.chmod(OAUTH2_STORAGE_FILE, 0o600)  # Restrict token file to owner read/write
        logger.info(f"Credentials saved to {OAUTH2_STORAGE_FILE}, expiry={credentials.expiry}")
    except OSError as e:
        logger.error(f"Failed to save OAuth tokens to '{OAUTH2_STORAGE_FILE}': {e}")
        sys.exit(1)  # Exit with non-zero status code

def refresh_token_with_retry(creds):
    """Attempt to refresh the token with retries."""
    retry_count = 0
    while retry_count < MAX_RETRIES:  # Retry up to MAX_RETRIES
        try:
            creds.refresh(Request())  # Attempt token refresh
            logger.info(f"Token refresh successful: new expiry={creds.expiry}")
            save_tokens(creds)  # Save refreshed tokens
            return True
        except HttpError as e:
            logger.error(f"HttpError refreshing token (attempt {retry_count+1}/{MAX_RETRIES}): status={e.resp.status}, content={e.content}")
        except RefreshError as e:
            logger.error(f"RefreshError refreshing token (attempt {retry_count+1}/{MAX_RETRIES}): {e}")
        except urllib.error.URLError as e:
            logger.error(f"Network error refreshing token (attempt {retry_count+1}/{MAX_RETRIES}): {e}")
        except Exception as e:
            logger.error(f"Unexpected error refreshing token (attempt {retry_count+1}/{MAX_RETRIES}): {e}")
        retry_count += 1
        sleep_seconds = max(30, (2 ** retry_count)) + random.random()  # Exponential backoff with jitter, minimum 30s
        logger.info(f"Retrying token refresh in {sleep_seconds:.2f} seconds...")
        time.sleep(sleep_seconds)
    logger.error(f"Token refresh failed after {MAX_RETRIES} retries.")
    return False

def authenticate_loopback():
    """
    First authorization with Google's loopback redirect for desktop apps.

    Starts a small web server on 127.0.0.1:<AUTH_PORT> and prints the authorization
    URL. On a headless system the user opens an SSH tunnel from a computer with a
    browser, e.g.  ssh -L 8080:127.0.0.1:8080 user@raspberrypi  and opens the URL
    in that computer's browser. Google redirects the browser to
    http://127.0.0.1:<AUTH_PORT>/, which the tunnel forwards to this server.

    The deprecated out-of-band flow (copy and paste of the code) is not used.
    Without a terminal (e.g. started from cron) no new authorization is started,
    so an unattended run does not wait forever.
    """
    if not sys.stdin.isatty():
        logger.error("No valid credentials found and no terminal available for a new authorization. "
                     "Run the script interactively with --no-upload to authorize.")
        print("No valid credentials found. Run the script interactively with --no-upload to authorize.")
        sys.exit(1)

    logger.info("No valid credentials found, starting loopback authorization.")
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
    prompt_message = (
        "\nAuthorize the application in a browser on a computer with a desktop.\n"
        f"On a headless system first open an SSH tunnel from that computer:\n"
        f"    ssh -L {AUTH_PORT}:127.0.0.1:{AUTH_PORT} <user>@<raspberrypi>\n"
        "and keep that session open. Then open this URL in the browser:\n\n{url}\n"
    )
    try:
        creds = flow.run_local_server(
            host="127.0.0.1",  # IPv4 loopback, also what the SSH tunnel forwards to
            port=AUTH_PORT,
            open_browser=False,
            authorization_prompt_message=prompt_message,
            success_message="Authorization completed. You may close this window.",
            timeout_seconds=AUTH_TIMEOUT_SECONDS,
            access_type="offline",  # Enable refresh token
            prompt="consent",  # Make sure a refresh token is issued
        )
    except Exception as e:
        logger.error(f"Authorization failed: {e}")
        print(f"Authorization failed: {e}")
        sys.exit(1)

    if not creds or not creds.refresh_token:
        logger.error("Authorization did not return a refresh token. Please authorize again.")
        print("Authorization did not return a refresh token. Please authorize again.")
        sys.exit(1)

    logger.info(f"Credentials obtained: expiry={creds.expiry}, has_refresh_token={bool(creds.refresh_token)}")
    if not creds.expiry:  # Set default expiry if none provided
        logger.warning("No expiry set after initial authentication, setting manually.")
        creds.expiry = datetime.now(timezone.utc) + timedelta(seconds=3600)
    save_tokens(creds)  # Save new credentials (mode 600)
    return creds

def get_authenticated_service(args):
    """
    Get an authenticated YouTube service object for headless systems.
    Ensures robust token refresh to avoid manual re-authentication.
    Proactively refreshes tokens before expiry or when invalid.
    Persists credentials after every refresh.
    """
    creds = None
    tokens = load_tokens()  # Load existing tokens
    if tokens:
        try:
            creds = Credentials(  # Initialize credentials from tokens
                token=tokens["access_token"],
                refresh_token=tokens["refresh_token"],
                client_id=tokens["client_id"],
                client_secret=tokens["client_secret"],
                token_uri=tokens["token_uri"],
                scopes=tokens["scopes"]
            )
            logger.info(f"Loaded credentials: expiry={creds.expiry}, has_refresh_token={bool(creds.refresh_token)}")

            # Check token expiry and refresh proactively
            current_time = datetime.now(timezone.utc)  # Get current UTC time
            should_refresh = False
            if not creds.refresh_token:  # No refresh token
                logger.warning("No refresh token available, forcing new authentication.")
                should_refresh = True
            elif creds.expiry:
                expiry_aware = creds.expiry
                if creds.expiry.tzinfo is None:  # Ensure timezone-aware expiry
                    expiry_aware = creds.expiry.replace(tzinfo=timezone.utc)
                time_to_expiry = expiry_aware - current_time
                logger.info(f"Token expiry: {creds.expiry}, time to expiry: {time_to_expiry}")
                should_refresh = (
                    creds.expired or  # Token is expired
                    time_to_expiry.total_seconds() < 600 or  # Less than 10 minutes remaining
                    time_to_expiry.total_seconds() <= FORCE_TOKEN_REFRESH_DAYS * 24 * 60 * 60 or  # Within refresh window
                    args.force_refresh  # Forced refresh via argument
                )
            else:
                logger.warning("No expiry set in credentials, forcing refresh.")
                should_refresh = True

            if should_refresh and creds.refresh_token:
                logger.info("Attempting to refresh token.")
                success = refresh_token_with_retry(creds)  # Try refreshing token
                if not success or not creds.valid:
                    logger.error("Token refresh failed or token still invalid, forcing new authentication.")
                    os.remove(OAUTH2_STORAGE_FILE) if os.path.exists(OAUTH2_STORAGE_FILE) else None  # Remove invalid token file
                    creds = None
        except (ValueError, json.JSONDecodeError) as e:
            logger.error(f"Invalid or corrupted credentials file ({e}), initiating new authentication.")
            os.remove(OAUTH2_STORAGE_FILE) if os.path.exists(OAUTH2_STORAGE_FILE) else None  # Remove corrupted file
            creds = None
        except Exception as e:
            logger.error(f"Unexpected error loading credentials ({e}), initiating new authentication.")
            os.remove(OAUTH2_STORAGE_FILE) if os.path.exists(OAUTH2_STORAGE_FILE) else None
            creds = None

    if not creds or not creds.valid:  # No valid credentials, start new authentication
        creds = authenticate_loopback()

    # Final validation and refresh
    if creds and (not creds.valid or creds.expired) and creds.refresh_token:
        logger.info("Credentials invalid or expired but refresh token available, attempting final refresh.")
        success = refresh_token_with_retry(creds)
        if not success:
            logger.error("Final refresh attempt failed. Please re-authenticate manually.")
            os.remove(OAUTH2_STORAGE_FILE) if os.path.exists(OAUTH2_STORAGE_FILE) else None
            sys.exit(1)

    return build(YOUTUBE_API_SERVICE_NAME, YOUTUBE_API_VERSION, credentials=creds)  # Return authenticated API client

def initialize_upload(youtube, options):
    """Initialize and execute the upload process for a video to YouTube."""
    tags = None
    if options.keywords:  # Split keywords if provided
        tags = options.keywords.split(",")

    body = dict(  # Construct video metadata
        snippet=dict(
            title=options.title,
            description=options.description,
            tags=tags,
            categoryId=options.category,
            defaultLanguage=options.language,
            defaultAudioLanguage=options.defaultAudioLanguage if options.defaultAudioLanguage else None,
            recordingDetails=dict(
                location=dict(
                    latitude=float(options.latitude) if options.latitude else None,
                    longitude=float(options.longitude) if options.longitude else None
                )
            ) if options.latitude and options.longitude else None
        ),
        status=dict(
            privacyStatus=options.privacyStatus,
            selfDeclaredMadeForKids=options.madeForKids,
            license=options.license,
            publicStatsViewable=options.publicStatsViewable,
            publishAt=options.publishAt if options.publishAt else None
        )
    )

    if options.ageGroup or options.gender or options.geo:  # Add targeting if specified
        body['status']['targeting'] = {}
        if options.ageGroup:
            body['status']['targeting']['ageGroup'] = options.ageGroup
        if options.gender:
            body['status']['targeting']['genders'] = [options.gender]
        if options.geo:
            body['status']['targeting']['countries'] = options.geo.split(',')

    try:
        insert_request = youtube.videos().insert(  # Create upload request
            part=",".join(body.keys()),
            body=body,
            media_body=MediaFileUpload(options.videofile, chunksize=-1, resumable=True)  # Enable resumable upload
        )

        response = resumable_upload(insert_request, enable_pause=options.enable_pause)  # Perform upload
        if response is None:  # Check if upload failed
            logger.error("Upload failed after retries.")
            # Send failure notification email
            failure_message = f"Video upload failed: {options.title}\n\nThe upload failed after maximum retries. Please check the logs for more details."
            send_email("Upload Failed", failure_message, getattr(options, 'email', None))
            sys.exit(1)  # Exit with non-zero status code

        # Send success notification email
        video_id = response.get('id', 'Unknown')
        video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id != 'Unknown' else "N/A"
        success_message = f"Video uploaded successfully!\n\nTitle: {options.title}\nVideo ID: {video_id}\nVideo URL: {video_url}\nDescription: {options.description}\nPrivacy Status: {options.privacyStatus}"
        send_email("Upload Successful", success_message, getattr(options, 'email', None))

        if options.thumbnail:  # Upload thumbnail if provided
            upload_thumbnail(youtube, response['id'], options.thumbnail)

        if options.playlistId:  # Add to playlist if specified
            add_video_to_playlist(youtube, response['id'], options.playlistId)

    except HttpError as e:  # Handle critical HTTP errors (e.g., 400 uploadLimitExceeded)
        logger.error(f"Critical HTTP error during upload: status={e.resp.status}, content={e.content}")
        # Send failure notification email (sanitize error details)
        error_summary = f"HTTP {e.resp.status}" if hasattr(e, 'resp') else "HTTP Error"
        failure_message = f"Video upload failed with HTTP error: {options.title}\n\nError: {error_summary}\n\nPlease check the logs for more details."
        send_email("Upload Failed - HTTP Error", failure_message, getattr(options, 'email', None))
        sys.exit(1)  # Exit with non-zero status code
    except Exception as e:  # Handle other unexpected errors
        logger.error(f"Unexpected error during upload: {e}")
        # Send failure notification email (sanitize error details)
        error_type = type(e).__name__
        failure_message = f"Video upload failed with unexpected error: {options.title}\n\nError Type: {error_type}\n\nPlease check the logs for more details."
        send_email("Upload Failed - Unexpected Error", failure_message, getattr(options, 'email', None))
        sys.exit(1)  # Exit with non-zero status code

def add_video_to_playlist(youtube, video_id, playlist_id):
    """Add the uploaded video to a specified playlist."""
    add_video_request = youtube.playlistItems().insert(
        part="snippet",
        body={
            'snippet': {
                'playlistId': playlist_id,
                'resourceId': {
                    'kind': 'youtube#video',
                    'videoId': video_id
                }
            }
        }
    )
    response = add_video_request.execute()  # Execute playlist addition
    logger.info(f"Video {video_id} added to playlist {playlist_id}")

def upload_thumbnail(youtube, video_id, thumbnail_path):
    """Upload a thumbnail for the video if specified."""
    try:
        request = youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(thumbnail_path)  # Upload thumbnail file
        )
        response = request.execute()
        logger.info(f"Thumbnail uploaded for video {video_id}: {response}")
    except HttpError as e:
        logger.error(f"An error occurred while uploading the thumbnail: {e}")

class KeyboardInputHandler:
    """Handle non-blocking keyboard input for pause/resume functionality."""
    def __init__(self):
        self.input_queue = queue.Queue()
        self.running = False
        self.thread = None
    
    def _input_thread(self):
        """Background thread that listens for keyboard input.
        Note: input() blocks, but since this runs in a daemon thread,
        it doesn't block the main upload process."""
        while self.running:
            try:
                key = input()
                self.input_queue.put(key)
            except EOFError:
                break
            except Exception:
                break
    
    def start(self):
        """Start the keyboard input listener thread."""
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._input_thread, daemon=True)
            self.thread.start()
    
    def stop(self):
        """Stop the keyboard input listener thread."""
        self.running = False
    
    def get_input(self):
        """Get input from the queue if available, non-blocking."""
        try:
            return self.input_queue.get_nowait()
        except queue.Empty:
            return None

def resumable_upload(insert_request, enable_pause=False):
    """Implement resumable upload with exponential backoff strategy and optional pause/resume."""
    response = None
    error = None
    retry = 0
    
    # Initialize keyboard input handler if pause is enabled
    keyboard_handler = None
    paused = False
    if enable_pause:
        keyboard_handler = KeyboardInputHandler()
        keyboard_handler.start()
        logger.info("Press 'p' to pause the upload")
        print("Press 'p' to pause the upload")
    
    while response is None and retry <= MAX_RETRIES:  # Retry up to MAX_RETRIES
        try:
            # Check for pause/resume input if enabled
            if enable_pause and keyboard_handler:
                key_input = keyboard_handler.get_input()
                if key_input and key_input.lower() == 'p':
                    if not paused:
                        paused = True
                        logger.info("Upload paused. Press 'p' to resume...")
                        print("\nUpload paused. Press 'p' to resume...")
                    else:
                        paused = False
                        logger.info("Upload resumed")
                        print("Upload resumed")
            
            # Wait while paused
            if paused:
                time.sleep(0.5)
                continue
            
            logger.info("Uploading file...")
            status, response = insert_request.next_chunk()  # Upload next chunk
            if response is not None:
                if 'id' in response:  # Check if upload succeeded
                    logger.info(f"Video id '{response['id']}' was successfully uploaded.")
                    if keyboard_handler:
                        keyboard_handler.stop()
                    return response
                else:
                    raise Exception(f"The upload failed with an unexpected response: {response}")
        except HttpError as e:
            if e.resp.status in RETRIABLE_STATUS_CODES:  # Retry on specific HTTP errors
                error = f"A retriable HTTP error {e.resp.status} occurred:\n{e.content}"
            else:
                logger.error(f"Non-retriable HTTP error {e.resp.status} occurred: {e.content}")
                if keyboard_handler:
                    keyboard_handler.stop()
                raise  # Raise non-retriable errors (e.g., 400)
        except RETRIABLE_EXCEPTIONS as e:  # Retry on specific exceptions
            error = f"A retriable error occurred: {e}"

        if error is not None:
            logger.error(error)
            retry += 1
            if retry > MAX_RETRIES:  # Return None if max retries exceeded
                logger.error(f"Upload failed after {MAX_RETRIES} retries.")
                if keyboard_handler:
                    keyboard_handler.stop()
                return None
            sleep_seconds = max(30, (2 ** retry)) + random.random()  # Exponential backoff with jitter, minimum 30s
            logger.info(f"Retrying upload (attempt {retry}/{MAX_RETRIES}) in {sleep_seconds:.2f} seconds...")
            time.sleep(sleep_seconds)

    if keyboard_handler:
        keyboard_handler.stop()
    return None

if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()  # Initialize argument parser
    parser.add_argument("--videofile", help="Video file to upload")
    parser.add_argument("--title", help="Video title", default="Test Title")
    parser.add_argument("--description", help="Video description", default="Test Description")
    parser.add_argument("--category", default="22", help="Numeric video category.")
    parser.add_argument("--keywords", help="Video keywords, comma separated", default="")
    parser.add_argument("--privacyStatus", choices=["public", "private", "unlisted"], default="public", help="Video privacy status.")
    parser.add_argument("--latitude", help="Latitude of the video location", type=float)
    parser.add_argument("--longitude", help="Longitude of the video location", type=float)
    parser.add_argument("--language", help="Language of the video", default="en")
    parser.add_argument("--playlistId", help="ID of the playlist where the video should be added")
    parser.add_argument("--thumbnail", help="Path to the thumbnail image file")
    parser.add_argument("--license", choices=['youtube', 'creativeCommon'], help="License of the video", default='youtube')
    parser.add_argument("--publishAt", help="ISO 8601 timestamp for scheduling video publish time")
    parser.add_argument("--publicStatsViewable", action="store_true", help="Whether video statistics should be public", default=False)
    parser.add_argument("--madeForKids", action="store_true", help="Set if the video is made for kids", default=False)
    parser.add_argument("--ageGroup", help="Age group for the video (e.g., 'age18_24')")
    parser.add_argument("--gender", help="Gender targeting for the video ('male', 'female')")
    parser.add_argument("--geo", help="Geographic targeting (comma-separated ISO 3166-1 alpha-2 country codes)")
    parser.add_argument("--defaultAudioLanguage", help="Default audio language for the video")
    parser.add_argument("--enable-pause", action="store_true", help="Enable interactive pause/resume during upload", default=False)
    parser.add_argument("--email", help="Override recipient email address for notifications (optional)")
    
    auth_group = parser.add_argument_group('Authentication or debugging related options')
    auth_group.add_argument("--no-upload", action="store_true", help="Only authenticate, do not upload the video")
    auth_group.add_argument("--force-refresh", action="store_true", help="Force token refresh for debugging")

    args = parser.parse_args()  # Parse command-line arguments

    if not args.no_upload and not args.videofile:  # Check for required video file
        logger.error("Please specify a valid file using the --videofile= parameter if not using --no-upload.")
        sys.exit(1)  # Exit with non-zero status code

    check_files()  # Verify required files and directories

    youtube = get_authenticated_service(args)  # Get authenticated API client
    try:
        if not args.no_upload:  # Perform upload if not in no-upload mode
            initialize_upload(youtube, args)
        else:
            logger.info("Authentication completed. No video uploaded.")
    except HttpError as e:  # Handle critical HTTP errors during upload
        logger.error(f"An HTTP error {e.resp.status} occurred: {e.content}")
        sys.exit(1)  # Exit with non-zero status code
    except Exception as e:  # Handle other unexpected errors
        logger.error(f"Unexpected error: {e}")
        sys.exit(1)  # Exit with non-zero status code

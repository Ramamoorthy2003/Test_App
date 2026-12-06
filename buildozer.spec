[app]

# (str) Title of your application
title = Silambam Scoreboard

# (str) Package name
package.name = silambamscoreboard

# (str) Package domain (needed for android packaging)
package.domain = org.silambam

# (str) Source code where the main.py lives
source.dir = .

# (list) Source files to include
source.include_exts = py,png,jpg,kv,atlas,wav

# (str) Application versioning
version = 1.0

# (list) Application requirements
# pyjnius is needed for the Wi-Fi lock and IP detection
requirements = python3,kivy,pyjnius,android

# (str) Supported orientation (landscape, portrait or all)
orientation = landscape

# (bool) Indicate if the application should be fullscreen or not
fullscreen = 1


#
# Android specific
#

# (list) Permissions - THIS is what fixes "network permission disabled"
android.permissions = INTERNET,ACCESS_NETWORK_STATE,ACCESS_WIFI_STATE,CHANGE_WIFI_STATE,CHANGE_NETWORK_STATE,WAKE_LOCK,ACCESS_FINE_LOCATION,ACCESS_COARSE_LOCATION,NEARBY_WIFI_DEVICES

# (int) Target Android API
android.api = 33

# (int) Minimum API your APK / AAB will support
android.minapi = 21

# (str) Android NDK version to use
android.ndk = 25b

# (bool) Automatically accept SDK license agreements
android.accept_sdk_license = True

# (list) The Android archs to build for
android.archs = arm64-v8a, armeabi-v7a

# (bool) Enable AndroidX support
android.enable_androidx = True

# (bool) Allow Android auto backup
android.allow_backup = True


#
# Python for android (p4a) specific
#

# (str) python-for-android branch to use
p4a.branch = master


[buildozer]

# (int) Log level (0 = error only, 1 = info, 2 = debug (with command output))
log_level = 2

# (int) Display warning if buildozer is run as root (0 = False, 1 = True)
warn_on_root = 1

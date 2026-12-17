#!/bin/sh
# Runs inside the macOS 12 VM, from the test disk scripts/test_macos12.sh attaches
# as /Volumes/YBTEST. Each step appends to results.txt there for the host to read.
#   sh /Volumes/YBTEST/guest.sh install|sample|count|prompt|move|dmg|stop
V=/Volumes/YBTEST
R="$V/results.txt"
APP="/Applications/YMCA Booker.app"
DL="$HOME/Downloads/YMCA Booker.app"
STANDIN="$HOME/MoveTest"
copies() { pgrep -x "YMCA Booker" | wc -l | tr -d ' '; }
yes_no() { if [ "$1" "$2" ]; then echo yes; else echo no; fi; }

case "$1" in
install)
  killall "YMCA Booker" 2>/dev/null; sleep 2
  M="$(hdiutil attach -nobrowse -readonly "$V"/*.dmg | awk -F'\t' '/\/Volumes\// {print $NF}')"
  rm -rf "$APP" && ditto "$M/YMCA Booker.app" "$APP"
  hdiutil detach "$M" -quiet
  {
    echo "macos=$(sw_vers -productVersion)"
    echo "build=$(defaults read "$APP/Contents/Info" CFBundleVersion)"
  } > "$R"
  open -a "$APP"; sleep 15
  echo "copies_after_install=$(copies)" >> "$R"
  ;;
sample)
  # The app's own screenshot mode: sample data, each tab saved as a PNG, then it quits.
  killall "YMCA Booker" 2>/dev/null; sleep 2
  # Saved locally first: the app would have to ask before writing to the test disk.
  rm -rf /tmp/yb-shots "$V/shots"; mkdir -p /tmp/yb-shots "$V/shots"
  open -W -a "$APP" --args -sampleData YES -screenshotDir /tmp/yb-shots
  cp /tmp/yb-shots/*.png "$V/shots/"
  echo "shots=$(ls "$V/shots" | tr '\n' ' ')" >> "$R"
  # Running again, so the restart that follows reopens it as well as the login item.
  open -a "$APP"; sleep 10
  ;;
count)
  sleep 5
  echo "copies_after_restart=$(copies)" >> "$R"
  echo "login_item=$(plutil -extract ProgramArguments.0 raw ~/Library/LaunchAgents/com.thomashan.ymcaautobook.login.plist 2>/dev/null)" >> "$R"
  ;;
prompt)
  # A copy in Downloads asks to move; the host takes a picture of the question.
  killall "YMCA Booker" 2>/dev/null; sleep 2
  M="$(hdiutil attach -nobrowse -readonly "$V"/*.dmg | awk -F'\t' '/\/Volumes\// {print $NF}')"
  rm -rf "$DL" && ditto "$M/YMCA Booker.app" "$DL"
  hdiutil detach "$M" -quiet
  rm -rf "$STANDIN" && mkdir "$STANDIN"
  open "$DL" --args -moveToApplicationsDir "$STANDIN" -sampleData YES
  ;;
move)
  killall "YMCA Booker" 2>/dev/null; sleep 2
  # Into an empty stand-in for Applications: copied there, opened from there, download gone.
  open "$DL" --args -moveToApplicationsDir "$STANDIN" -sampleData YES -moveToApplicationsAnswer move
  sleep 20
  {
    echo "moved=$(yes_no -d "$STANDIN/YMCA Booker.app")"
    echo "download_left=$(yes_no -d "$DL")"
    echo "running_moved=$(pgrep -f "$STANDIN/YMCA Booker.app/Contents/MacOS" | wc -l | tr -d ' ')"
  } >> "$R"
  killall "YMCA Booker" 2>/dev/null; sleep 2
  # The same build already in Applications: that one opens and keeps its place, the download goes.
  ditto "$STANDIN/YMCA Booker.app" "$DL"
  open "$DL" --args -moveToApplicationsAnswer move
  sleep 20
  {
    echo "installed_kept=$(yes_no -d "$APP")"
    echo "download_left_2=$(yes_no -d "$DL")"
    echo "running_installed=$(pgrep -f "^$APP/Contents/MacOS" | wc -l | tr -d ' ')"
    echo "copies_after_move=$(copies)"
  } >> "$R"
  ;;
dmg)
  # The disk image's window, as someone opening the download sees it.
  M="$(hdiutil attach -readonly "$V"/*.dmg | awk -F'\t' '/\/Volumes\// {print $NF}')"
  open "$M"
  ;;
stop)
  sync
  echo test | sudo -S shutdown -h now
  ;;
esac

from syncboard import SyncBoard
from time import sleep

with SyncBoard.connect() as sb:          # auto-discovers the port
    sb.initialise(led_board=True)        # attach boards + enable

    # e.g. calibrate channel 2 and set 100 mA max current
    sb.leds.calibrate(channel=8, max_current_a=0.1)

    input("Press Enter to end the test...")
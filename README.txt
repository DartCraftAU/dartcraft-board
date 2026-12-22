DartCraft board software

setup.sh            Run on a fresh board. Settings you may want to change are at the top.
release.json        Tells boards which version is newest
dartcraft-board-*   The packed software that setup.sh and updates install
src/                The source. Change it here
make-release.py     Packs src/ into a new version:  python3 make-release.py 1.0.1 "What changed"
setup-card.pdf      Customer card, A6. The same card fits every board

CHANGE SOMETHING
Edit src/, run make-release.py with a higher number, copy this folder to the server again,
then press Settings > Check now on the board, or run setup.sh on it again.

ON THE BOARD
journalctl -u dartcraft-board -f       what it is doing
sudo dartcraft-image                   makes the clean card image (use a 32 GB card in that board)

UPDATES FOR CUSTOMERS (GITHUB)
1. Put this folder in a public repository called dartcraft-board
2. In setup.sh set CUSTOMER_UPDATE_URL to
     https://github.com/YOURNAME/dartcraft-board/releases/latest/download
   Card images made after that look there. Your own test board keeps using the MAAS server
3. To send an update: test it from the MAAS server first, upload the changed files to GitHub,
   then Actions > Publish an update > Run workflow

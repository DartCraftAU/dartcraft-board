# DartCraft: picks which of the two system copies starts, then hands over to that copy's own start script.
# The start-up part of the card holds /a/ and /b/, each a complete set of start files. Which copy to start is kept on two spots of
# the card outside every partition, so writing it can't damage a file. Two spots, as the plug may be pulled while one is written.
#   slot    the copy in use            try     a freshly updated copy to try once
#   ok_a, ok_b    1 when that copy is complete and has worked
#   left    starts left before the copy in use counts as broken. The running system sets it back to 5
#   starts         counts every start (hexadecimal), also those that leave no other trace
#   now, why      what was started this time, and the reason. Only for the running system to read
# system/two-copies reads and writes the same. It is compiled into two-copies.scr with:
#   mkimage -C none -A arm64 -T script -d two-copies.cmd two-copies.scr
setenv dcaddr 0x4f000000
setenv dcone 0x102000
setenv dctwo 0x102800
setenv dcpart ${devtype} ${devnum}:${distro_bootpart}
setenv slot a; setenv try; setenv ok_a 1; setenv ok_b 0; setenv left 5; setenv starts 0
if test -e ${dcpart} /b/boot.scr; then setenv ok_b 1; fi
${devtype} dev ${devnum}
setenv dcgot 0
if ${devtype} read ${dcaddr} ${dcone} 2; then if env import -c ${dcaddr} 0x400 slot try ok_a ok_b left starts; then setenv dcgot 1; fi; fi
if test "${dcgot}" = "0"; then if ${devtype} read ${dcaddr} ${dctwo} 2; then env import -c ${dcaddr} 0x400 slot try ok_a ok_b left starts; fi; fi
if test "${slot}" = "b"; then setenv dcother a; setenv dcotherok ${ok_a}; else setenv slot a; setenv dcother b; setenv dcotherok ${ok_b}; fi

# There is no button: switching the board on 6 times in a row, without it getting as far as being ready, goes to the other copy
setenv why normal
setenv now ${slot}
if test "${try}" = "a" || test "${try}" = "b"; then
	setenv now ${try}; setenv try; setenv why try
elif test "${left}" = "0"; then
	if test "${dcotherok}" = "1"; then setenv slot ${dcother}; setenv now ${dcother}; setenv why broken; fi
	setenv left 5
fi
if test "${why}" != "try" && itest ${left} > 0; then setexpr left ${left} - 1; fi
if test ! -e ${dcpart} /${now}/boot.scr; then
	if test "${now}" = "a"; then setenv now b; else setenv now a; fi
	setenv why missing
fi

# Written before anything starts, so an updated copy that hangs is not tried twice. Can't it be written, then it isn't tried at all
if test "${starts}" = ""; then setenv starts 0; fi
setexpr starts ${starts} + 1
env export -c -s 0x400 ${dcaddr} slot try ok_a ok_b left now why starts
setenv dcgot 1
${devtype} write ${dcaddr} ${dcone} 2 || setenv dcgot 0
${devtype} write ${dcaddr} ${dctwo} 2 || setenv dcgot 0
if test "${dcgot}" = "0" && test "${why}" = "try"; then setenv now ${slot}; setenv why normal; fi
echo "DartCraft: copy ${now} (${why})"
setenv prefix /${now}/
load ${dcpart} ${scriptaddr} ${prefix}boot.scr
source ${scriptaddr}

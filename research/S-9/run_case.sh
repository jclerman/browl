#!/bin/bash
# Runs inside the container. usage: run_case.sh NAME -- command...
# Writes /out/NAME.{time,stdout,stderr,rc}; 30-min timeout; GNU time -v for wall time and peak RSS.
name=$1; shift; [ "$1" = "--" ] && shift
/usr/bin/time -v -o /out/$name.time timeout -s TERM -k 15 ${TMO:-1800} "$@" > /out/$name.stdout 2> /out/$name.stderr
echo $? > /out/$name.rc

set x [expr 9**9**9**9]
set y [expr 10**10**7]
set p [expr 2*5]
create_clock -name C -period $p [get_ports clk]

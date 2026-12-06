-- Round 3 (A): process variables built in loops.
-- Hand answers: rdata_reg[k]/D <- mem_reg[0..3][k] + raddr[1:0] (no register for rdata_v: written before read);
-- par = xor of wdata[3:0] (starts from the constant '0', no feedback through p);
-- cnt = number of ones in wdata (starts from 0).  20 flops: mem 16 + rdata 4.
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity r3_varloop is port(clk: in std_logic; raddr: in std_logic_vector(1 downto 0); we: in std_logic;
  waddr: in std_logic_vector(1 downto 0); wdata: in std_logic_vector(3 downto 0);
  rdata: out std_logic_vector(3 downto 0); par: out std_logic; cnt: out std_logic_vector(2 downto 0));
end;
architecture rtl of r3_varloop is
  type arr_t is array(0 to 3) of std_logic_vector(3 downto 0);
  signal mem : arr_t;
begin
  process(clk)
    variable rdata_v : std_logic_vector(3 downto 0);
  begin
    if rising_edge(clk) then
      if we = '1' then mem(to_integer(unsigned(waddr))) <= wdata; end if;
      rdata_v := (others => '0');
      for i in mem'range loop
        if to_integer(unsigned(raddr)) = i then
          rdata_v := rdata_v or mem(i);
        end if;
      end loop;
      rdata <= rdata_v;
    end if;
  end process;
  process(all)
    variable p : std_logic;
    variable c : unsigned(2 downto 0);
  begin
    p := '0'; c := (others => '0');
    for j in 0 to 3 loop
      p := p xor wdata(j);
      if wdata(j) = '1' then c := c + 1; end if;
    end loop;
    par <= p;
    cnt <= std_logic_vector(c);
  end process;
end;

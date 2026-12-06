-- Round 2 (F1): async reset with the constant on either side of = / /=, generic polarity, OR-ed resets.
-- Expected (by hand): q1..q8 all have rst/rst_n on R and only d on D; rst_n: q1,q2,q3,q4,q7,q8 active low
-- (RST_ACTIVE='0' default); rst: q5,q6,q8 active high. With -G RST_ACTIVE='1': q4, q7 become active high.
library ieee; use ieee.std_logic_1164.all;
entity arst is generic (RST_ACTIVE : std_logic := '0'; HI : boolean := true);
  port (clk, rst_n, rst, d : in std_logic; q1, q2, q3, q4, q5, q6, q7, q8 : out std_logic); end;
architecture rtl of arst is
  constant C_ON : std_logic := '1';
begin
  p1 : process (clk, rst_n) begin
    if rst_n = '0' then q1 <= '0'; elsif rising_edge(clk) then q1 <= d; end if; end process;
  p2 : process (clk, rst_n) begin
    if '0' = rst_n then q2 <= '0'; elsif rising_edge(clk) then q2 <= d; end if; end process;
  p3 : process (clk, rst_n) begin
    if (not rst_n) = '1' then q3 <= '0'; elsif rising_edge(clk) then q3 <= d; end if; end process;
  p4 : process (clk, rst_n) begin
    if to_stdulogic(RST_ACTIVE) = rst_n then q4 <= '1'; elsif rising_edge(clk) then q4 <= d; end if; end process;
  p5 : process (clk, rst) begin
    if C_ON = rst then q5 <= '0'; elsif clk'event and clk = '1' then q5 <= d; end if; end process;
  p6 : process (clk, rst) begin
    if '0' /= rst then q6 <= '0'; elsif rising_edge(clk) then q6 <= d; end if; end process;
  p7 : process (clk, rst_n) begin
    if RST_ACTIVE = rst_n then q7 <= '0'; elsif rising_edge(clk) then q7 <= d; end if; end process;
  p8 : process (clk, rst, rst_n) begin
    if rst = '1' or rst_n = '0' then q8 <= '0'; elsif rising_edge(clk) then q8 <= d; end if; end process;
end;

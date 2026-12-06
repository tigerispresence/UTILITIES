-- Equivalence pair, VHDL side (see eq_pair.sv). Hand-checked expectations in tests/run_tests.py (t_eq_pair).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package eq_pkg is
  constant DW : integer := 8;
  type st_t is (S_IDLE, S_LOAD, S_RUN);
  type pkt_t is record
    valid : std_logic;
    data  : std_logic_vector(DW-1 downto 0);
  end record;
end package;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.eq_pkg.all;

entity eq_stage is
  generic (W : integer := 4);
  port (clk : in std_logic; rst_n : in std_logic; d : in std_logic_vector(W-1 downto 0);
        q : out std_logic_vector(W-1 downto 0));
end entity;

architecture rtl of eq_stage is
begin
  process (clk, rst_n)
  begin
    if rst_n = '0' then
      q <= (others => '0');
    elsif rising_edge(clk) then
      q <= d;
    end if;
  end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.eq_pkg.all;

entity eq_top is
  generic (LANES : integer := 2);
  port (
    clk, rst_n  : in  std_logic;
    clk_b       : in  std_logic;
    en, sel     : in  std_logic;
    mode        : in  std_logic_vector(1 downto 0);
    a, b        : in  std_logic_vector(DW-1 downto 0);
    pkt_i       : in  pkt_t;
    sum_o       : out std_logic_vector(DW-1 downto 0);
    y_o         : out std_logic_vector(DW-1 downto 0);
    cnt_o       : out std_logic_vector(3 downto 0);
    busy_o      : out std_logic;
    sync_o      : out std_logic;
    lane_o      : out std_logic_vector(LANES*4-1 downto 0)
  );
end entity;

architecture rtl of eq_top is
  signal a_q, b_q, sum_q : unsigned(DW-1 downto 0);
  signal mux_s           : std_logic_vector(DW-1 downto 0);
  signal sel_s           : std_logic_vector(DW-1 downto 0);
  signal cnt             : integer range 0 to 15;
  signal st              : st_t;
  signal data_q          : std_logic_vector(DW-1 downto 0);
  signal acc_q           : unsigned(DW-1 downto 0);
  signal meta, sync      : std_logic;
  signal neg_q           : std_logic;
  signal busy_s          : std_logic;
  type lane_arr_t is array (0 to LANES-1) of std_logic_vector(3 downto 0);
  signal lane_d          : lane_arr_t;
  component eq_stage is
    generic (W : integer := 4);
    port (clk : in std_logic; rst_n : in std_logic; d : in std_logic_vector(W-1 downto 0);
          q : out std_logic_vector(W-1 downto 0));
  end component;
begin
  -- registered inputs, async active-low reset
  p_in : process (clk, rst_n)
  begin
    if rst_n = '0' then
      a_q <= (others => '0');
      b_q <= (others => '0');
    elsif rising_edge(clk) then
      a_q <= unsigned(a);
      b_q <= unsigned(b);
    end if;
  end process;

  -- adder stage with sync reset
  p_sum : process (clk)
  begin
    if rising_edge(clk) then
      if rst_n = '0' then
        sum_q <= (others => '0');
      else
        sum_q <= a_q + b_q;
      end if;
    end if;
  end process;
  sum_o <= std_logic_vector(sum_q);

  -- when/else and with/select
  mux_s <= std_logic_vector(a_q) when sel = '1' else std_logic_vector(b_q);
  with mode select
    sel_s <= std_logic_vector(a_q)           when "00",
             std_logic_vector(b_q)           when "01",
             std_logic_vector(a_q xor b_q)   when "10",
             (others => '0')                 when others;
  y_o <= mux_s or sel_s;

  -- FSM + integer counter
  p_fsm : process (clk, rst_n)
  begin
    if rst_n = '0' then
      st  <= S_IDLE;
      cnt <= 0;
    elsif rising_edge(clk) then
      case st is
        when S_IDLE => if en = '1' then st <= S_LOAD; end if;
        when S_LOAD => st <= S_RUN; cnt <= 0;
        when S_RUN  =>
          if cnt = 15 then st <= S_IDLE; else cnt <= cnt + 1; end if;
        when others => st <= S_IDLE;
      end case;
    end if;
  end process;
  cnt_o  <= std_logic_vector(to_unsigned(cnt, 4));
  busy_s <= '1' when st /= S_IDLE else '0';
  busy_o <= busy_s;

  -- record field, variable in a clocked process
  p_rec : process (clk)
    variable v : unsigned(DW-1 downto 0);
  begin
    if rising_edge(clk) then
      if pkt_i.valid = '1' then
        data_q <= pkt_i.data;
      end if;
      v := acc_q + unsigned(pkt_i.data);
      acc_q <= v;
    end if;
  end process;

  -- second clock domain: 2-FF synchronizer and a falling-edge flop
  p_sync : process (clk_b)
  begin
    if rising_edge(clk_b) then
      meta <= busy_s;
      sync <= meta;
    end if;
  end process;
  sync_o <= sync;
  p_neg : process (clk)
  begin
    if falling_edge(clk) then
      neg_q <= sync;
    end if;
  end process;

  -- for-generate of a component
  g_lane : for i in 0 to LANES-1 generate
    lane_d(i) <= std_logic_vector(a_q(3 downto 0)) when i = 0 else data_q(3 downto 0);
    u_st : eq_stage generic map (W => 4)
      port map (clk => clk, rst_n => rst_n, d => lane_d(i), q => lane_o(i*4+3 downto i*4));
  end generate;
end architecture;
